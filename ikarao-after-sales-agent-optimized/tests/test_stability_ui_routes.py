"""Offline checks for the workbench status strip, using temporary mailbox stores."""
import os
import time
import unittest
from unittest.mock import patch
import test_mailboxes_backend as fixture
from app import mail_sync, main, stability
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
