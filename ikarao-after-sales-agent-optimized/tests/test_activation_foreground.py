"""Open a pending email and check its activation probe with local test providers."""
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import threading
import time
import unittest
from unittest.mock import patch

from anyio.from_thread import start_blocking_portal

from app import activation_foreground, activation_pending, company_device_lookup as devices
from app import feature_routes, mail_sync, stored_mail
from test_stored_mail import login, message
import test_workbench

S3='BKS3b26030192376'
X2='BKX2a25100190008'
STAMP='2026-08-17 09:22:45'
FIRST='a'*32
SECOND='b'*32
THIRD='c'*32


class ActivationForeground(unittest.TestCase):
    setUp=test_workbench.TestWorkbench.setUp
    tearDown=test_workbench.TestWorkbench.tearDown
    ready=test_workbench.TestWorkbench.ready

    def prepare(self, fetch, *, queue=True):
        self.client=login()
        self.client.portal=self.enterContext(start_blocking_portal())
        self.queue=Path(self.tmp.name)/'pending.db'
        env={'MAIL_STORED_TEXT_ENABLED':'true',
             'COMPANY_SN_LOOKUP_CONFIG':json.dumps({'environment':'production','url':devices.PRODUCTION_URL,'mailbox_ids':['default']}),
             'COMPANY_SN_PRODUCTION_AUTHORIZATION':'local-fixture'}
        if queue:
            env['MAIL_ACTIVATION_PENDING_QUEUE']=str(self.queue)
            with sqlite3.connect(self.queue) as db:
                db.executescript("""CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT);
                    CREATE TABLE provider(query_group TEXT PRIMARY KEY,state TEXT,attempt INTEGER,due REAL,payload TEXT);
                    CREATE TABLE member(key TEXT PRIMARY KEY,mailbox TEXT,thread TEXT,message TEXT,category TEXT,query_group TEXT,status TEXT);
                    CREATE TABLE activation_open_priority(query_group TEXT PRIMARY KEY,focused_at REAL,expires REAL);""")
        stack=self.enterContext(ExitStack())
        stack.enter_context(patch.dict(os.environ,env))
        self.fetch=stack.enter_context(patch.object(devices,'fetch',side_effect=fetch))
        for target in ('app.review_routes.gmail','app.main.gmail_call','app.inquiry_resolution.resolve',
                       'app.document_reading.enrich','app.chinese_reading.process'):
            stack.enter_context(patch(target,side_effect=AssertionError('unexpected '+target)))
        self.archive=mail_sync.store()

    def case(self,text,*,thread='one',mid='m1',state='pending'):
        view={'thread_id':thread,'subject':'Fixture','turns':[message(mid,text)]}
        summary={'reply_state':state,'customer':'guest@example.test','latest_customer_message_id':mid}
        if state=='no_reply':
            summary['disposition']={'reason':'fixture'}
        self.archive.save(view,summary,['guest@example.test'])
        stored_mail.prepare_profile(self.archive,thread)

    def action(self,client=None,*,start=False,opened=FIRST,thread='one',mid='m1'):
        path='/review/threads/'+thread+'/activation-status'
        fields={'open_id':opened,'message_id':mid}
        client=client or self.client
        return client.post(path,json=fields) if start else client.get(path,params=fields)

    def wait(self,*,opened=FIRST):
        for _ in range(110):
            response=self.action(opened=opened)
            self.assertEqual(response.status_code,200,response.text)
            value=response.json()
            if not value['waiting']:
                return value
            time.sleep(.035)
        self.fail('lookup did not complete')

    def exhausted(self):
        cfg,_,authority=devices.activation_access()
        scope=hashlib.sha256(authority.encode()).hexdigest()
        email='guest@example.test'
        key=activation_pending._digest(['activation-only-scoped-v4',scope,cfg,'default',self.archive.mailbox,'one',email,'m1',S3])
        group=activation_pending._digest(['default',scope,email,S3],compact=True)
        profiles=feature_routes.store()
        with profiles.db() as db:
            db.execute('CREATE TABLE company_activation_cohort_guard (key TEXT PRIMARY KEY,batch TEXT,disposition TEXT)')
            db.execute("INSERT INTO company_activation_cohort_guard VALUES (?,'fixture','skipped_exhausted')",(key,))
            devices.save_activation_snapshot(db,key,'fixture',json.dumps(devices.result('not_found')))
        with sqlite3.connect(self.queue) as db:
            db.execute("INSERT INTO provider VALUES (?,'skipped_exhausted',4,0,?)",(group,json.dumps(devices.result('not_found'))))
        return group

    def test_old_miss_late_success_deduplicates_and_persists(self):
        entered,release=threading.Event(),threading.Event()
        def fetch(cfg,serial):
            entered.set()
            self.assertEqual(serial,S3)
            release.wait(4)
            return devices.result('found',first_activated_at=STAMP)
        self.prepare(fetch)
        self.addCleanup(release.set)
        self.case('My speaker does not work. Serial Number: '+S3)
        group=self.exhausted()
        initial=self.action().json()
        self.assertTrue(initial['requestable'])
        self.assertEqual(initial['activation']['status'],'not_found')
        self.fetch.assert_not_called()
        self.assertTrue(self.action(start=True).json()['waiting'])
        self.assertTrue(entered.wait(3))
        self.assertTrue(self.action(start=True).json()['waiting'])
        self.assertTrue(self.action(start=True,opened=SECOND).json()['waiting'])
        self.assertTrue(self.action(opened=SECOND).json()['waiting'])
        release.set()
        self.assertEqual(self.wait()['activation']['first_activated_at'],STAMP)
        self.assertEqual(self.action(start=True,opened=THIRD).json()['activation']['first_activated_at'],STAMP)
        self.assertEqual(self.client.get('/review/threads/one/customer-profile').json()['activation']['first_activated_at'],STAMP)
        self.fetch.assert_called_once()
        with sqlite3.connect(self.queue) as db:
            self.assertEqual(db.execute('SELECT attempt,state FROM provider WHERE query_group=?',(group,)).fetchone(),
                             (4,'skipped_exhausted'))

    def test_late_serial_and_failed_lookup_reopen_without_gmail(self):
        self.prepare(lambda cfg,serial:devices.result('error','timeout'), queue=False)
        self.case('Which model should I buy? Order number IKA8765.')
        self.assertTrue(self.action().json()['waiting_for_sn'])
        self.assertFalse(self.action(start=True).json()['waiting'])
        self.fetch.assert_not_called()
        self.case("I purchased my Shell S3 and it stopped working. Thank you for your consideration.\nSerial Number: "+S3)
        value=self.action().json()
        self.assertTrue(value['requestable'])
        self.assertEqual(value['activation']['serial_number'],S3)
        self.assertTrue(self.action(start=True).json()['waiting'])
        self.assertEqual(self.wait()['activation']['reason'],'timeout')
        self.assertFalse(self.action(start=True).json()['waiting'])
        self.fetch.assert_called_once()

    def test_pending_identity_and_authorization_guard(self):
        self.prepare(lambda *args: self.fail('provider called without confirmed pending SN'))
        self.case('I am comparing these models. Example serial number: '+S3)
        self.assertFalse(self.action(start=True).json()['waiting'])
        self.case("I purchased my Shell S3 and it stopped working. Thank you for your consideration.\n"
                  "Here is the seller listing example:\nSerial Number: "+S3)
        self.assertFalse(self.action(start=True).json()['waiting'])
        self.case("I purchased my Shell S3 and it stopped working. This is their device SN: "+S3)
        self.assertFalse(self.action(start=True).json()['waiting'])
        self.case('I need help with this speaker. Serial Number: '+S3,thread='answered',mid='finished',state='replied')
        self.assertEqual(self.action(thread='answered',mid='finished',start=True).json()['activation']['reason'],'changed')
        self.case('I need help with this speaker. Serial Number: '+S3,mid='new')
        self.assertEqual(self.action(start=True).json()['activation']['reason'],'changed')
        response=self.client.post('/review/threads/one/activation-status',
                                  headers={'X-Mailbox-Id':'no-access','X-Mailbox-Revision':'0'},
                                  json={'open_id':FIRST,'message_id':'new'})
        self.assertIn(response.status_code,(403,404,409))
        self.fetch.assert_not_called()

    def test_rate_limit_respects_retry_after_without_resetting_worker(self):
        import httpx

        original=devices.fetch
        transport=httpx.MockTransport(lambda request:httpx.Response(429,headers={'Retry-After':'900'}))
        self.prepare(lambda cfg,serial:original(cfg,serial,transport=transport))
        self.case('My speaker does not work. Serial Number: '+S3)
        group=self.exhausted()
        now=time.time()
        self.assertTrue(self.action(start=True).json()['waiting'])
        self.assertEqual(self.wait()['activation']['reason'],'rate_limited')
        with sqlite3.connect(self.queue) as db:
            due=float(db.execute("SELECT value FROM meta WHERE key='next_provider_at'").fetchone()[0])
            self.assertGreaterEqual(due,now+899)
            self.assertEqual(db.execute('SELECT attempt,state FROM provider WHERE query_group=?',(group,)).fetchone(),
                             (4,'skipped_exhausted'))
        self.assertFalse(self.action(start=True).json()['waiting'])
        self.fetch.assert_called_once()

    def test_new_mail_during_lookup_cannot_use_old_time(self):
        entered,release=threading.Event(),threading.Event()
        def fetch(cfg,serial):
            entered.set()
            release.wait(4)
            return devices.result('found',first_activated_at=STAMP)
        self.prepare(fetch)
        self.addCleanup(release.set)
        self.case('My speaker does not work. Serial Number: '+S3)
        self.assertTrue(self.action(start=True).json()['waiting'])
        self.assertTrue(entered.wait(3))
        self.case('My new speaker does not work. Serial Number: '+X2,mid='m2')
        release.set()
        self.assertEqual(self.action().json()['activation']['reason'],'changed')
        for _ in range(100):
            if not activation_foreground.TASKS:
                break
            time.sleep(.025)
        current=self.action(mid='m2').json()
        self.assertIsNone(current['activation']['first_activated_at'])
        self.fetch.assert_called_once()
