"""Offline checks for the workbench status strip, using temporary mailbox stores."""
import os
import sqlite3
import time
import unittest
from unittest.mock import patch
import test_api
import test_mailboxes_backend as fixture
from app import mail_sync, mailboxes, main, stability, review_routes, unified_inbox
from app.mail_archive import MailArchive
from app.llm_providers import normalize_chat_completions_url


class WorkbenchHealth(unittest.TestCase):
    def setUp(self):
        f=self.f=fixture.Mailboxes()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.addCleanup(f.tearDown)
        os.environ['MAIL_SYNC_ENABLED']='true'
        self.headers=f.h(dict(id='default',revision=0))
        self.store=mail_sync.store()

    def read(self):
        r=self.f.admin.get('/review/automation',headers=self.headers)
        self.assertEqual(r.status_code,200,r.text)
        return r.json()['health']

    def retry(self):
        return self.f.admin.post('/review/sync-retry',headers=self.headers,json={})

    def retry_all(self, actor=None, **kwargs):
        return (actor or self.f.admin).post('/review/sync-retry-all', json={}, **kwargs)

    def paused_boxes(self):
        box = self.f.add()
        self.headers = self.f.h(self.f.first)
        second = MailArchive(mail_sync.archive_path(), box['email'])
        for mirror in (self.store, second):
            mirror.update_state(error='RuntimeError', failure_count=4, sync_paused=True)
        return second

    async def sync_page(self, method, *args):
        if method == 'archive_profile':
            return dict(emailAddress=main.get_settings().support_email, historyId='100')
        if method == 'archive_sync_page':
            return dict(count=0, next_page_token='')
        raise AssertionError(method)

    def test_retry_all_resumes_both_mailboxes_and_respects_cooldown(self):
        second = self.paused_boxes()
        with patch.object(main, 'gmail_call', side_effect=self.sync_page) as gmail:
            response = self.retry_all()
            self.assertEqual(response.status_code, 200, response.text)
            data = response.json()
            self.assertTrue(data['updated'])
            self.assertEqual((data['total_mailboxes'], data['retryable'], data['retried_count'],
                              data['updated_count'], data['skipped_count'], data['cooldown_count'],
                              data['failed_count']), (2, 2, 2, 2, 0, 0, 0))
            self.assertEqual({row['email'] for row in data['results']}, {self.store.mailbox, second.mailbox})
            for row in data['results']:
                self.assertEqual(set(row), {'id','email','channel','status','sync_error','updated','can_retry',
                                            'sync_paused','auto_recovering','older_paused','older_error','next_sync'})
                self.assertFalse(row['can_retry'] or row['sync_paused'] or row['auto_recovering'])
                self.assertEqual((row['status'], row['sync_error'], row['updated']), ('updated', None, True))
            self.assertEqual(self.retry_all().status_code, 409)
            for mirror in (self.store, second):
                self.assertFalse(mirror.state()['sync_paused'])
                mirror.update_state(error='TimeoutError')
            self.assertEqual(self.retry_all().status_code, 429)
            self.assertEqual(gmail.await_count, 4)

    def test_retry_all_shares_single_mailbox_cooldown(self):
        self.paused_boxes()
        with patch.object(mail_sync, 'tick') as tick:
            self.assertEqual(self.retry().status_code, 200)
        tick.assert_awaited_once_with(force=True)
        with patch.object(main, 'gmail_call', side_effect=self.sync_page):
            data = self.retry_all().json()
        self.assertEqual((data['cooldown_count'], data['retried_count'], data['updated_count']), (1, 1, 1))
        self.assertEqual({r['id']:r['status'] for r in data['results']},
                         {'default':'cooldown', self.f.second['id']:'updated'})

    def test_retry_all_reports_binding_db_failure_but_omits_denied_mailbox(self):
        self.paused_boxes()
        def fail_binding(box, uid, sid):
            if box['id'] == 'default':
                raise sqlite3.OperationalError('private database detail')
            raise review_routes.HTTPException(403, 'private revocation detail')
        with patch.object(review_routes, '_retry_binding', side_effect=fail_binding), patch.object(mail_sync, 'tick') as tick:
            response = self.retry_all()
        tick.assert_not_awaited()
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertFalse(data['updated'])
        self.assertEqual((data['total_mailboxes'], data['retryable'], data['retried_count'], data['failed_count']),
                         (1, 0, 0, 1))
        self.assertEqual(data['results'], [dict(id='default', email=self.store.mailbox, channel=self.f.first['channel'],
                                                status='failed', sync_error=None, updated=False)])
        self.assertNotIn('private', response.text)

    def test_retry_all_isolates_recheck_failure_and_redacts_details(self):
        self.paused_boxes()
        first = min('default', self.f.second['id'])
        def recheck():
            if mailboxes.current.get().box['id'] == first:
                raise RuntimeError('private failure detail')
        with patch.object(mailboxes, 'recheck', side_effect=recheck), patch.object(main, 'gmail_call', side_effect=self.sync_page):
            response = self.retry_all()
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('private', response.text)
        data = response.json()
        self.assertEqual((data['retryable'], data['retried_count'], data['failed_count'], data['updated_count']), (2, 1, 1, 1))
        self.assertEqual([r['status'] for r in data['results']], ['failed','updated'])

    def test_retry_all_staff_scope_and_no_false_success(self):
        second = self.paused_boxes()
        self.f.change(member_ids=[])
        with patch.object(mail_sync, 'tick') as tick:
            response = self.retry_all(self.f.staff)
        tick.assert_awaited_once_with(force=True)
        self.assertNotIn(second.mailbox, response.text)
        data = response.json()
        self.assertEqual(data['total_mailboxes'], 1)
        self.assertFalse(data['updated'])
        self.assertEqual(data['results'][0]['status'], 'attempted')
        self.assertTrue(second.state()['sync_paused'])

    def test_retry_all_omits_mailbox_revoked_during_another_retry(self):
        self.paused_boxes()
        self.f.change(member_ids=[self.f.uid])
        original = unified_inbox.eligible
        def ordered(*args):
            boxes, unavailable = original(*args)
            return sorted(boxes, key=lambda b: b['id'] != 'default'), unavailable
        visited = []
        async def revoke(force):
            visited.append(mailboxes.current.get().box['id'])
            self.f.change(member_ids=[])
            self.store.update_state(error=None, sync_paused=False, last_success=time.time())
        with patch.object(unified_inbox, 'eligible', side_effect=ordered), patch.object(mail_sync, 'tick', side_effect=revoke):
            response = self.retry_all(self.f.staff)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(visited, ['default'])
        for field in ('id', 'email', 'channel'):
            self.assertNotIn(self.f.second[field], response.text)
        data = response.json()
        self.assertEqual([data[k] for k in ('total_mailboxes','retryable','retried_count','updated_count',
                                            'failed_count','skipped_count','cooldown_count')], [1,1,1,1,0,0,0])

    def test_retry_all_drops_already_processed_revision_and_recounts(self):
        self.paused_boxes()
        visited = []
        async def change_revision(force):
            visited.append(mailboxes.current.get().box['id'])
            if len(visited) == 2:
                with mailboxes.init().connection() as db:
                    db.execute('UPDATE mailboxes SET revision=revision+1 WHERE id=?', (visited[0],))
            mail_sync.store().update_state(error=None, sync_paused=False, last_success=time.time())
        with patch.object(mail_sync, 'tick', side_effect=change_revision):
            response = self.retry_all()
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual([r['id'] for r in data['results']], visited[1:])
        self.assertEqual([data[k] for k in ('total_mailboxes','retryable','retried_count','updated_count')], [1]*4)

    def test_retry_all_rejects_session_revoked_during_tick(self):
        self.store.update_state(error='RuntimeError')
        async def invalidate(force):
            with mailboxes.init().connection() as db:
                db.execute('DELETE FROM sessions WHERE token=?', (mailboxes.current.get().session_hash,))
        with patch.object(mail_sync, 'tick', side_effect=invalidate):
            response = self.retry_all()
        self.assertEqual(response.status_code, 403)
        self.assertNotIn(self.store.mailbox, response.text)

    def test_older_failure_is_not_recovery_after_main_success(self):
        self.store.update_state(older_paused=True, older_error='TimeoutError')
        async def partial(force):
            self.store.update_state(last_success=time.time(), error=None, older_paused=False, older_error='TimeoutError')
        with patch.object(mail_sync, 'tick', side_effect=partial):
            data = self.retry_all().json()
        self.assertFalse(data['updated'])
        self.assertEqual(data['updated_count'], 0)
        self.assertEqual(data['results'][0]['status'], 'attempted')
        self.assertTrue(data['results'][0]['older_error'])

    def test_retry_all_requires_human_session_and_same_origin(self):
        with patch.object(mail_sync, 'tick') as tick:
            self.assertEqual(self.retry_all(headers={'origin':'https://other.example.test'}).status_code, 403)
            with patch.object(review_routes.UserStore, 'initialized', return_value=False):
                self.assertEqual(self.retry_all(self.f.client, headers=test_api.HEADERS).status_code, 403)
            tick.assert_not_awaited()

    def test_retry_all_skips_quota_but_allows_immediate_network_probe(self):
        second = self.paused_boxes()
        for mirror, error in [(self.store, 'TransportError'), (second, 'gmail_rate_limited')]:
            mirror.update_state(error=error, auto_recovering=mirror is self.store, sync_paused=False, next_sync=time.time()+900)
        health = self.read()
        self.assertTrue(health['auto_recovering'] and health['can_retry'])
        self.assertEqual(health['sync_error'], 'sync_failed')
        with patch.object(main, 'gmail_call', side_effect=self.sync_page):
            data = self.retry_all().json()
        self.assertEqual((data['retryable'], data['updated_count'], data['skipped_count']), (1, 1, 1))
        self.assertEqual({r['id']:r['status'] for r in data['results']},
                         {'default':'updated', self.f.second['id']:'skipped'})
        self.assertFalse(self.read()['auto_recovering'])
        self.assertEqual(second.state()['error'], 'gmail_rate_limited')
        self.assertFalse(second.state()['auto_recovering'])

    def test_actual_state_and_redaction(self):
        self.store.update_state(last_success=time.time()-1000,error=None)
        self.assertEqual(self.read()['sync_error'],'delayed')
        self.store.update_state(error='private exception',token='private cursor')
        state=self.read()
        self.assertEqual(state['sync_error'],'sync_failed')
        self.assertNotIn('private',str(state))
        self.assertTrue(state['can_retry'])
        with patch.object(mail_sync,'store',side_effect=RuntimeError('unreadable')):
            self.assertEqual(self.read()['sync_error'],'unavailable')

    def test_first_sync_grace_period(self):
        with patch.object(stability,'_started',time.monotonic()):
            self.assertIsNone(self.read()['sync_error'])
        with patch.object(stability,'_started',time.monotonic()-181):
            self.assertEqual(self.read()['sync_error'],'delayed')

    def test_current_provider_circuit(self):
        s=main.get_settings()
        key=(s.llm_provider,s.llm_model,'' if s.llm_provider=='gemini' else normalize_chat_completions_url(s.llm_base_url))
        c=stability.Circuit()
        c.until=time.monotonic()+30
        with patch.dict(stability._circuits,{key:c},clear=True):
            self.assertTrue(self.read()['ai_paused'])
            c.until=0
            self.assertFalse(self.read()['ai_paused'])

    def test_recovery_is_bounded_and_explicit(self):
        self.store.update_state(error='TimeoutError')
        async def success(force):
            self.assertTrue(force)
            self.store.update_state(error=None,last_success=time.time())
        with patch.object(mail_sync,'tick',side_effect=success) as tick:
            self.assertIn(self.f.admin.post('/review/sync-retry',json={}).status_code,[403,409])
            result=self.retry()
            self.assertEqual(result.status_code,200,result.text)
            self.assertTrue(result.json()['updated'])
            self.store.update_state(error='TimeoutError')
            self.assertEqual(self.retry().status_code,429)
            tick.assert_awaited_once()

    def test_no_blind_retry(self):
        with patch.object(mail_sync,'tick') as tick:
            for error in ['gmail_rate_limited','storage_low',None]:
                self.store.update_state(error=error,last_success=time.time())
                self.assertEqual(self.retry().status_code,409)
            os.environ['MAIL_SYNC_ENABLED']='false'
            self.store.update_state(error='TimeoutError')
            self.assertEqual(self.retry().status_code,409)
            tick.assert_not_awaited()

    def test_busy_lease_is_not_a_success(self):
        self.store.update_state(error='TimeoutError')
        with patch.object(mail_sync,'tick'):
            self.assertFalse(self.retry().json()['updated'])
