"""Mailbox mirror and cutoff tests, synthetic mail only."""
import asyncio
import base64
import errno
import json
import socket
import ssl
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import MagicMock, call, patch
import test_api
import test_workbench
from app import main
from app.customer_history import identity
from app.mail_archive import MailArchive,CUTOFF_MS
from app.mail_sync import RECOVERY_BATCH,save_raw,store,tick


class TransportError(Exception):
    pass


def http_error(status, reason=''):
    exc = TransportError()
    exc.resp = SimpleNamespace(status=status)
    exc.content = json.dumps({'error':{'errors':[{'reason':reason}]}}).encode()
    return exc

class TestHistoryStore(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.path=Path(self.tmp.name)/'archive.db'
        self.store=MailArchive(self.path,'support@example.com')
    def tearDown(self):self.tmp.cleanup()
    def save(self,tid,ms,state='pending',email='customer@example.com'):
        self.store.save({'thread_id':tid,'subject':'Question','turns':[{'id':tid,'received_ms':ms,'body':'Full email'}]},
                        {'reply_state':state,'customer':email},[email])
    def test_exact_cutoff_and_old_context_access_without_old_list_backfill(self):
        self.save('old',CUTOFF_MS-1);self.save('today',CUTOFF_MS)
        self.assertEqual([t['id'] for t in self.store.search()['threads']],['today'])
        self.assertEqual(self.store.get('old')['turns'][0]['body'],'Full email')
        self.assertEqual(len(self.store.customer('customer@example.com')),2)
    def test_all_mail_includes_notices_pending_excludes_and_customer_reopens(self):
        self.save('receipt',CUTOFF_MS,'notice');self.save('customer',CUTOFF_MS,'replied')
        self.assertEqual(self.store.search('all')['total'],2)
        self.assertEqual(self.store.search('pending')['total'],0)
        self.save('customer',CUTOFF_MS+1,'pending')
        self.assertEqual(self.store.search('pending')['total'],1)
    def test_pagination_persistence_mailbox_separation_and_deletion(self):
        for i in range(105):self.save(str(i),CUTOFF_MS+i)
        self.assertEqual(self.store.search()['next_offset'],100)
        self.assertEqual(len(self.store.search(offset=100)['threads']),5)
        self.assertEqual(MailArchive(self.path,'other@example.com').search()['total'],0)
        self.assertEqual(MailArchive(self.path,'support@example.com').search()['total'],105)
        self.store.remove('3');self.assertIsNone(self.store.get('3'))
    def test_old_thread_new_message_includes_a_year_of_context(self):
        self.store.save({'thread_id':'long','subject':'Question','turns':[
            {'id':'year-old','received_ms':CUTOFF_MS-365*86400000,'body':'Earlier promise'},
            {'id':'new','received_ms':CUTOFF_MS+1,'body':'Follow-up'}]},
            {'reply_state':'pending','customer':'customer@example.com'},['customer@example.com'])
        self.assertEqual(self.store.search()['total'],1)
        self.assertEqual(len(self.store.get('long')['turns']),2)
    def test_exact_email_identity_not_same_name_or_gmail_query_injection(self):
        self.assertEqual(identity({'turns':[{'sender':'Alex <alex@example.com>'}]},'support@example.com'),'alex@example.com')
        self.assertEqual(identity({'turns':[{'sender':'Alex'}]},'support@example.com'),'')
        self.assertEqual(identity({'turns':[{'sender':'bad OR from:someone@example.com'}]},'support@example.com'),'')

class TestHistoryAPI(unittest.TestCase):
    ready=test_api.TestAPI.ready
    setUp=test_workbench.TestWorkbench.setUp
    tearDown=test_workbench.TestWorkbench.tearDown
    def test_all_recent_mail_recorded_separate_from_review_events(self):
        archive=store()
        archive.save({'thread_id':'recent','subject':'Original question','turns':[{'id':'m','received_ms':CUTOFF_MS,'body':'Question'}]},
                     {'reply_state':'pending','customer':'customer@example.com'},['customer@example.com'])
        self.assertEqual(self.client.get('/review/mailbox',headers=test_api.HEADERS).json()['total'],1)
        self.assertEqual(self.client.get('/review/mailbox?state=all',headers=test_api.HEADERS).json()['total'],1)
        self.assertEqual(self.client.get('/review/threads/recent',headers=test_api.HEADERS).json()['turns'][0]['body'],'Question')
        self.assertEqual(self.client.get('/review/history',headers=test_api.HEADERS).json()['total'],0)
        self.runner.process_ticket.assert_not_called();self.gmail.send_review_draft.assert_not_called()
    def test_recent_pending_cursor_filters_and_live_removal(self):
        archive=store()
        for i in range(124):
            tid=f"case{i:03d}"
            archive.save({'thread_id':tid,'subject':'Headset','turns':[{'id':tid,'received_ms':CUTOFF_MS}]},
                         {'reply_state':'pending' if i<122 else 'replied' if i==122 else 'notice',
                          'customer':'buyer@example.com','has_agent_draft':i%2==0},[])
        for tid, ready in [('historical', False), ('historical-ready', True)]:
            archive.save({'thread_id':tid,'subject':'Headset','turns':[{'id':tid,'received_ms':CUTOFF_MS-1}]},
                         {'reply_state':'pending','customer':'buyer@example.com','has_agent_draft':ready},[])
        def get(group='all', token='', q='', scope='archive'):
            return self.client.get('/review/mailbox',params=dict(state='pending',scope=scope,
               draft_filter=group,page_token=token,q=q),headers=test_api.HEADERS)
        first=get().json()
        self.assertEqual((first['total'],len(first['threads'])),(122,100))
        self.assertEqual(get(scope='recent').json()['threads'],first['threads'])
        self.assertEqual(archive.search('all',scope='archive')['total'],126)
        self.assertEqual(get(q='historical').json()['total'],0)
        self.assertEqual(get('attention').json()['total'],61)
        self.assertEqual(get('ready',q='Headset').json()['total'],61)
        self.assertEqual(get(q='not-found').json()['total'],0)
        archive.remove('case000')
        last=get(token=first['next_page_token']).json()
        self.assertEqual([r['id'] for r in last['threads']],[f'case{i:03d}' for i in range(100,122)])
        self.assertEqual(last['next_page_token'],'')
        self.assertEqual(get(token='123').status_code,422)
        self.runner.process_ticket.assert_not_called()
        self.gmail.send_review_draft.assert_not_called()

    def test_profile_returns_server_permissions_and_no_password_data(self):
        self.assertEqual(self.client.get('/review/profile').status_code,401)
        response=self.client.get('/review/profile',headers=test_api.HEADERS).json()
        self.assertTrue(response['permissions']['manage_accounts'])
        self.client.post('/review/users',headers=test_api.HEADERS,json={'username':'staff','name':'Staff','role':'staff','password':'1234'})
        origin={'Origin':'http://testserver'}
        self.client.post('/review/connect',headers=origin,json={'username':'staff','password':'1234'})
        response=self.client.get('/review/profile').json()
        self.assertTrue(response['permissions']['edit_drafts']);self.assertFalse(response['permissions']['manage_accounts'])
        self.assertFalse(any('password' in k for k in response['user']))
    def test_sync_page_does_not_invoke_model_and_only_advances_after_success(self):
        self.gmail.archive_sync_page=MagicMock(return_value={'count':3,'next_page_token':'page2'})
        asyncio.run(tick(force=True));state=store().state()
        self.assertEqual(state['token'],'page2');self.assertEqual(state['phase'],'recent')
        self.gmail.archive_sync_page.side_effect=TimeoutError()
        asyncio.run(tick(force=True));self.assertEqual(store().state()['token'],'page2')
        self.runner.process_ticket.assert_not_called();self.assertEqual(self.gmail.created,[])

class TestCustomerArchiveFallback(TestHistoryAPI):
    def test_archived_older_mail_survives_unavailable_gmail_search(self):
        from app.customer_history import search
        archive=store()
        archive.save({'thread_id':'current','subject':'Now','turns':[{'id':'m','sender':'Alex <alex@example.com>','received_ms':CUTOFF_MS}]},
                     {'thread_id':'current','reply_state':'pending','customer':'alex@example.com'},['alex@example.com'])
        archive.save({'thread_id':'old','subject':'One year ago','turns':[{'id':'oldm','sender':'alex@example.com','received_ms':CUTOFF_MS-365*86400000}]},
                     {'thread_id':'old','reply_state':'replied','customer':'alex@example.com'},['alex@example.com'])
        client=MagicMock();client.support_email='support@ikarao.com'
        client.service.users.return_value.threads.return_value.list.return_value.execute.side_effect=TimeoutError()
        value=search(client,'current')
        self.assertTrue(value['gmail_unavailable'])
        self.assertIn('old',[t['thread_id'] for t in value['threads']])
    def test_recent_full_sync_complete_then_incremental_uses_initial_history(self):
        self.gmail.archive_sync_page=MagicMock(return_value={'count':2,'next_page_token':''})
        asyncio.run(tick(force=True))
        self.assertEqual(store().state()['phase'],'incremental')
        self.gmail.archive_history_changes=MagicMock(return_value={'history_id':'123','token':''})
        asyncio.run(tick(force=True))
        self.gmail.archive_history_changes.assert_called_once_with('100','')
        self.assertEqual(store().state()['history_id'],'123')
        self.runner.process_ticket.assert_not_called()

    def test_expired_history_reconciles_pending_threads_missing_from_recent_sweep(self):
        from app.mail_sync import retry_one

        class NotFound(Exception):
            resp = type('Response', (), {'status': 404})()

        archive = store()
        for tid in ('t-kept', 't-stale'):
            archive.save(
                {'thread_id': tid, 'subject': 'Question',
                 'turns': [{'id': tid, 'received_ms': CUTOFF_MS}]},
                {'reply_state': 'pending'}, [],
            )
        archive.update_state(phase='incremental', history_id='90')
        self.gmail.archive_history_changes = MagicMock(side_effect=NotFound())

        asyncio.run(tick(force=True))

        self.gmail.archive_history_changes.assert_called_once_with('90', '')
        expired = archive.state()
        self.assertEqual(expired['error'], 'history_expired')
        self.assertEqual(expired['phase'], 'recent')
        self.assertIs(expired['recovery_required'], True)

        captured = []

        def recent_page(query, token):
            captured.append(archive.state()['recovery_pending'])
            return {'count': 1, 'thread_ids': ['t-kept'], 'next_page_token': ''}

        self.gmail.archive_sync_page = MagicMock(side_effect=recent_page)
        self.gmail.service = MagicMock()
        threads = self.gmail.service.users.return_value.threads.return_value
        threads.get.return_value.execute.side_effect = NotFound()
        self.gmail.archive_retry_one = MagicMock(wraps=lambda tid: retry_one(self.gmail, tid))

        asyncio.run(tick(force=True))

        self.assertEqual(captured, [['t-kept', 't-stale']])
        self.gmail.archive_retry_one.assert_called_once_with('t-stale')
        self.assertIsNone(archive.get('t-stale'))
        self.assertEqual([row['id'] for row in archive.search('pending')['threads']], ['t-kept'])
        recovered = archive.state()
        self.assertEqual(recovered['phase'], 'incremental')
        self.assertIs(recovered['recovery_required'], False)
        self.assertEqual(recovered['recovery_pending'], [])

    def test_recovery_reconciles_at_most_one_batch_per_tick(self):
        archive = store()
        missing = [f't-{i:03}' for i in range(RECOVERY_BATCH + 2)]
        archive.update_state(recovery_required=True, recovery_pending=[*missing, 't-kept'])
        self.gmail.archive_sync_page = MagicMock(return_value={
            'count': 1, 'thread_ids': ['t-kept'], 'next_page_token': '',
        })
        self.gmail.archive_retry_one = MagicMock()

        asyncio.run(tick())

        state = archive.state()
        self.assertEqual(self.gmail.archive_retry_one.call_args_list, [call(tid) for tid in missing[:RECOVERY_BATCH]])
        self.assertEqual(state['phase'], 'recent')
        self.assertTrue(state['recovery_required'])
        self.assertEqual(state['recovery_pending'], missing[RECOVERY_BATCH:])
        self.assertEqual(state['next_sync'], 0)

        self.gmail.archive_retry_one.reset_mock()
        asyncio.run(tick())

        self.assertEqual(self.gmail.archive_retry_one.call_args_list, [call(tid) for tid in missing[RECOVERY_BATCH:]])
        self.gmail.archive_sync_page.assert_called_once()
        state = archive.state()
        self.assertEqual(state['phase'], 'incremental')
        self.assertEqual(state['history_id'], '100')
        self.assertFalse(state['recovery_required'])
        self.assertEqual(state['recovery_pending'], [])

    def test_recovery_rate_limit_checkpoints_progress_and_backs_off(self):
        archive = store()
        timestamp = time.time()
        for status, reason in [
            (429, None), (403, 'rateLimitExceeded'), (403, 'userRateLimitExceeded'), (403, 'quotaExceeded'),
        ]:
            with self.subTest(status=status, reason=reason), patch('time.time',return_value=timestamp) as clock:
                error = RuntimeError()
                error.resp = SimpleNamespace(status=status, get={'retry-after':'180'}.get)
                error.content = json.dumps({'error': {'errors': [{'reason': reason}]}}).encode()
                archive.update_state(phase='recent', recovery_required=True, next_sync=0,
                                     recovery_pending=['t-done', 't-limited', 't-waiting'])
                self.gmail.archive_sync_page = MagicMock(return_value={
                    'count': 0, 'thread_ids': [], 'next_page_token': '',
                })
                self.gmail.archive_retry_one = MagicMock(side_effect=[None, error, error])

                before = time.time()
                asyncio.run(tick())

                state = archive.state()
                self.assertEqual(self.gmail.archive_retry_one.call_args_list, [call('t-done'), call('t-limited')])
                self.assertEqual(state['phase'], 'recent')
                self.assertTrue(state['recovery_required'])
                self.assertEqual(state['recovery_pending'], ['t-limited', 't-waiting'])
                self.assertEqual(state['error'], 'gmail_rate_limited')
                self.assertEqual(state['failure_count'], 1)
                self.assertGreaterEqual(state['next_sync'], before + 180)
                self.assertEqual(archive.failures(), [])

                self.gmail.archive_retry_one.reset_mock()
                asyncio.run(tick())
                self.gmail.archive_retry_one.assert_not_called()
                asyncio.run(tick(force=True))
                self.gmail.archive_retry_one.assert_not_called()
                clock.return_value = state['next_sync'] + 1
                asyncio.run(tick(force=True))
                self.gmail.archive_retry_one.assert_called_once_with('t-limited')
                self.assertEqual(archive.state()['failure_count'], 2)

                self.gmail.archive_retry_one.reset_mock(side_effect=True)
                clock.return_value = archive.state()['next_sync'] + 1
                timestamp = clock.return_value + 1000
                asyncio.run(tick())
                self.assertEqual(self.gmail.archive_retry_one.call_args_list, [call('t-limited'), call('t-waiting')])
                self.gmail.archive_sync_page.assert_called_once()
                state = archive.state()
                self.assertEqual(state['recovery_pending'], [])
                self.assertEqual(state['failure_count'], 0)
                self.assertIsNone(state['error'])

    def test_graceful_worker_restart_does_not_leave_a_fifteen_minute_running_job(self):
        async def scenario():
            started=asyncio.Event()
            async def execute(job):
                started.set();await asyncio.Event().wait()
            job,_=self.ops.enqueue('scan',{'dry_run':True})
            with patch.object(main,'execute_job',side_effect=execute):
                task=asyncio.create_task(main.run_one_job())
                await started.wait();task.cancel()
                with self.assertRaises(asyncio.CancelledError):await task
            self.assertEqual(self.ops.get('job:'+job['id'])['status'],'queued')
            self.assertEqual(self.ops.get('job:'+job['id'])['attempts'],0)
        asyncio.run(scenario())

    def test_low_disk_space_pauses_sync_before_any_gmail_call(self):
        with patch('app.mail_sync.shutil.disk_usage',return_value=type('Disk',(),{'free':100})()):
            asyncio.run(tick(force=True))
        self.assertEqual(store().state()['error'],'storage_low')
        self.runner.process_ticket.assert_not_called()
    def test_cloud_storage_status_requires_explicit_deployment_confirmation(self):
        with patch.dict('os.environ',{'ARCHIVE_STORAGE_CONFIRMED':'server-volume'}):
            self.assertTrue(store().status()['cloud_verified'])
        with patch.dict('os.environ',{'ARCHIVE_STORAGE_CONFIRMED':''}):
            self.assertFalse(store().status()['cloud_verified'])

    def test_sync_stops_after_three_retries_and_resumes_only_on_request(self):
        from app.review_routes import _workbench_health
        clock_start = time.time()
        self.gmail.archive_sync_page = MagicMock(side_effect=RuntimeError('private detail'))
        with patch('time.time', return_value=clock_start) as clock, self.assertLogs('ikarao.mail_sync') as logs:
            for invocation, wait in enumerate([60, 120, 240, 0], start=1):
                asyncio.run(tick())
                state = store().state()
                self.assertEqual(self.gmail.archive_sync_page.call_count, invocation)
                self.assertEqual(state['sync_paused'], invocation == 4)
                self.assertFalse(state['auto_recovering'])
                self.assertEqual(state['next_sync'] - clock.return_value, wait)
                if wait:
                    clock.return_value += wait - 1
                    asyncio.run(tick())
                    self.assertEqual(self.gmail.archive_sync_page.call_count, invocation)
                    clock.return_value += 1
            clock.return_value += 86400
            asyncio.run(tick())
            self.assertEqual(self.gmail.archive_sync_page.call_count, 4)
            self.assertEqual(_workbench_health(main.get_settings())['sync_error'], 'retries_exhausted')
            self.gmail.archive_sync_page.side_effect = None
            self.gmail.archive_sync_page.return_value = {'next_page_token':'', 'count':0}
            asyncio.run(tick(force=True))
            self.assertFalse(store().state()['sync_paused'])
            self.assertEqual(store().state()['failure_count'], 0)
        self.assertEqual(len(logs.output), 4)
        self.assertNotIn('private detail', ''.join(logs.output))

    def test_long_provider_cooldown_remains_the_base_for_subsequent_retries(self):
        from app.mail_sync import recovery
        for phase, key in [('incremental', 'sync_retry_delay'), ('older', 'older_retry_delay')]:
            state = {}
            for wait, expected in [(300, 300), (0, 600), (0, 1200), (0, 0)]:
                state.update(recovery(state, phase, RuntimeError(), wait))
                self.assertEqual(state[key], expected)

    def test_transient_sync_probes_and_recovers_automatically_or_on_request(self):
        from app.review_routes import _workbench_health
        archive = store()
        for exc in (TimeoutError(), BrokenPipeError(), TransportError(), http_error(503)):
            for manual in (False, True):
                with self.subTest(exc=exc, manual=manual), patch('time.time', return_value=time.time()) as clock, \
                        patch.dict('os.environ', {'MAIL_SYNC_ENABLED':'true'}), patch('app.mail_sync.alert') as alert:
                    archive.update_state(phase='recent', next_sync=0, failure_count=0, auto_recovering=False)
                    # gmail_call retries a broken pipe once inside each idempotent page read.
                    reads = 2 if isinstance(exc, BrokenPipeError) else 1
                    page = self.gmail.archive_sync_page = MagicMock(side_effect=exc)
                    for attempt, wait in enumerate((60, 120, 240, 900), 1):
                        asyncio.run(tick())
                        state = archive.state()
                        self.assertEqual(page.call_count, attempt * reads)
                        self.assertEqual(state['failure_count'], attempt)
                        self.assertEqual(state['next_sync'], clock.return_value + wait)
                        self.assertEqual(state['sync_retry_delay'], wait)
                        self.assertFalse(state['sync_paused'])
                        self.assertEqual(state['auto_recovering'], attempt == 4)
                        if attempt < 4:
                            asyncio.run(tick(force=True))
                            self.assertEqual(page.call_count, attempt * reads)
                            clock.return_value += wait
                    self.assertNotIn(call('mail_sync_retries_exhausted'), alert.call_args_list)
                    health = _workbench_health(main.get_settings())
                    self.assertTrue(health['can_retry'] and health['auto_recovering'])
                    self.assertEqual(health['sync_error'], 'sync_failed')
                    page.side_effect = None
                    page.return_value = {'next_page_token':'', 'count':0}
                    if not manual:
                        clock.return_value += 899
                        asyncio.run(tick())
                        self.assertEqual(page.call_count, 4 * reads)
                        clock.return_value += 1
                    asyncio.run(tick(force=manual))
                    self.assertEqual(page.call_count, 4 * reads + 1)
                    state = archive.state()
                    self.assertEqual(state['last_success'], clock.return_value)
                    self.assertIsNone(state['error'])
                    self.assertFalse(state['sync_paused'] or state['auto_recovering'])
                    self.assertEqual((state['failure_count'], state['sync_retry_delay']), (0, 0))

    def test_hard_errors_override_transport_class(self):
        from app.mail_sync import LostLease, recovery
        class OAuthRefreshError(TransportError):
            pass
        invalid = TransportError()
        invalid.content = b'{"error":"invalid_grant"}'
        for exc in (http_error(400), http_error(401), http_error(403,'forbidden'), http_error(404),
                    OAuthRefreshError(), invalid, TransportError('invalid_grant'), LostLease(),
                    RuntimeError(), ValueError(), OSError(errno.ENOSPC, 'full'),
                    FileNotFoundError(errno.ENOENT, 'missing'), ssl.SSLCertVerificationError(),
                    type('PeerCertificateError', (TransportError,), {})()):
            with self.subTest(error=exc):
                state = {}
                for _ in range(4):
                    state.update(recovery(state, 'recent', exc))
                self.assertTrue(state['sync_paused'])
                self.assertFalse(state['auto_recovering'])
                self.assertEqual(state['sync_retry_delay'], 0)

    def test_probe_classification_and_interval_bounds(self):
        from app.mail_sync import _is_transient_sync_error, recovery
        class WrappedError(TransportError):
            pass
        for exc in (WrappedError(), ConnectionResetError(), ssl.SSLError(), socket.gaierror(socket.EAI_AGAIN, 'dns'),
                    OSError(errno.EHOSTUNREACH, 'offline'), OSError(errno.ENETUNREACH, 'offline')):
            self.assertTrue(_is_transient_sync_error(exc))
        for code in (499, 500, 503, 599, 600):
            self.assertEqual(_is_transient_sync_error(Exception(), code), 500 <= code < 600)
        for configured, minimum, expected in [('1',0,60), ('125',0,125), ('9999',0,3600), ('900',1500,1500)]:
            with patch.dict('os.environ', {'GMAIL_SYNC_TRANSIENT_PROBE_INTERVAL_SEC':configured}):
                result = recovery(dict(failure_count=5,sync_retry_delay=900), 'incremental', TimeoutError(), minimum)
                self.assertEqual(result['sync_retry_delay'], expected)

    def test_quota_exhaustion_requires_manual_retry_after_cooldown(self):
        from app.mail_sync import recovery, sync_deferred
        for code, reason in [(429,''), (403,'quotaExceeded'), (403,'rateLimitExceeded'), (403,'userRateLimitExceeded')]:
            state = recovery(dict(failure_count=3), 'incremental', http_error(code,reason), 120)
            self.assertFalse(state['auto_recovering'])
            self.assertTrue(state['sync_paused'])
            self.assertEqual(state['error'], 'gmail_rate_limited')
            self.assertTrue(sync_deferred(state, force=True))
            self.assertEqual(state['sync_retry_delay'], 0)
            with patch('time.time', return_value=state['next_sync']):
                self.assertTrue(sync_deferred(state, force=False))
                self.assertFalse(sync_deferred(state, force=True))

    def test_expired_history_during_probe_enforces_transition_wait(self):
        archive = store()
        archive.update_state(phase='incremental', history_id='90', failure_count=4,
                             sync_retry_delay=900, auto_recovering=True, error='TimeoutError')
        self.gmail.archive_history_changes = MagicMock(side_effect=http_error(404))
        self.gmail.archive_sync_page = MagicMock(return_value={'count':0, 'next_page_token':''})
        with patch('time.time', return_value=time.time()) as clock:
            asyncio.run(tick())
            state = archive.state()
            self.assertEqual(state['error'], 'history_expired')
            self.assertEqual(state['next_sync'], clock.return_value + 30)
            self.assertFalse(state['auto_recovering'] or state['sync_paused'])
            self.assertEqual((state['failure_count'], state['sync_retry_delay']), (0, 0))
            clock.return_value += 29
            asyncio.run(tick(force=True))
            self.gmail.archive_sync_page.assert_not_called()
            clock.return_value += 1
            asyncio.run(tick(force=True))
            self.gmail.archive_sync_page.assert_called_once()

    def test_tick_cannot_commit_or_release_after_lease_takeover(self):
        archive = store()
        before = archive.update_state(phase='incremental', history_id='90', inbound_draft_since_ms=1,
                                      failure_count=4, auto_recovering=True, error='TimeoutError')
        key = 'mail-archive-sync'
        def take_over(*args):
            owner = self.ops.get('lease:'+key)['owner']
            self.ops.release(key, owner)
            self.assertTrue(self.ops.acquire(key, 'replacement', 120))
            return {'history_id':'101', 'token':''}
        self.gmail.archive_history_changes = MagicMock(side_effect=take_over)
        with patch('app.mail_sync.alert') as alert:
            asyncio.run(tick())
        alert.assert_called_once_with('sync_lease_lost')
        self.assertEqual(archive.state(), before)
        self.assertEqual(self.ops.get('lease:'+key)['owner'], 'replacement')

    def test_older_pause_does_not_block_new_mail(self):
        from app.mail_sync import recovery
        archive = store()
        state = {}
        for attempt in range(4):
            state.update(recovery(state, 'older', TimeoutError()))
        self.assertTrue(state['older_paused'])
        archive.update_state(**state, phase='incremental', history_id='100')
        self.gmail.archive_sync_page = MagicMock()
        with patch.dict('os.environ', {'MAIL_ARCHIVE_OLDER':'true'}):
            asyncio.run(tick())
        self.gmail.archive_sync_page.assert_not_called()
        self.assertTrue(archive.state()['last_success'])
        self.assertTrue(archive.state()['older_paused'])

    def test_gmail_rate_limit_backs_off_without_advancing_page(self):
        class QuotaError(Exception):
            resp=type('Reply',(),{'status':403})()
            content=b'{"error":{"errors":[{"reason":"rateLimitExceeded"}]}}'
        self.gmail.archive_sync_page=MagicMock(side_effect=QuotaError())
        before=time.time();asyncio.run(tick(force=True));first=store().state()
        self.assertEqual(first['error'],'gmail_rate_limited');self.assertGreaterEqual(first['next_sync'],before+59)
        self.assertEqual(first.get('token',''),'')
        asyncio.run(tick(force=True))
        self.assertEqual(store().state()['next_sync'],first['next_sync'])
        self.gmail.archive_sync_page.assert_called_once()
        with patch('time.time',return_value=first['next_sync']+2):
            asyncio.run(tick(force=True));second=store().state()
            self.assertGreaterEqual(second['next_sync'],time.time()+119)

class TestSmallGmailBatches(unittest.TestCase):
    @patch.dict('os.environ', {'MAIL_SYNC_BATCH_SIZE': '5'})
    def test_batch_concurrency_is_bounded(self):
        from app.gmail_batch import read_many
        client=MagicMock();sizes=[]
        def batch(callback):
            b=MagicMock();items=[]
            b.add.side_effect=lambda request,request_id:items.append(request_id)
            b.execute.side_effect=lambda:sizes.append(len(items))
            return b
        client.service.new_batch_http_request.side_effect=batch
        read_many(client,[{'id':str(i)} for i in range(12)],lambda i:i,lambda *args:None)
        self.assertEqual(sizes,[5,5,2])
