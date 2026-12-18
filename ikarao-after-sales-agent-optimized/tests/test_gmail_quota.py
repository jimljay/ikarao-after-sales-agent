"""No external calls. Exercise the real workbench, scan and history paths."""
import asyncio
import json
import unittest
import time
from dataclasses import replace
from unittest.mock import MagicMock, patch

from googleapiclient.errors import HttpError
from httplib2 import Response
import test_api
import test_workbench
from test_stability_backend import raw
from app import gmail_quota, main, mail_sync, review_routes
from app.gmail_client import GmailServiceClient


def refusal(reason, seconds=125, message=''):
    body=json.dumps({'error':{'errors':[{'reason':reason}], 'message':message}}).encode()
    return HttpError(Response({'status':'403','retry-after':str(seconds)}),body,
                     uri='https://gmail.googleapis.com/gmail/v1/users/me/threads/private-id')


class GmailLimits(unittest.TestCase):
    setUp=test_workbench.TestWorkbench.setUp
    tearDown=test_workbench.TestWorkbench.tearDown
    ready=test_api.TestAPI.ready

    def test_shared_project_deadline_and_user_isolation(self):
        first=replace(main.get_settings(),gmail_client_id='123-desktop')
        second=replace(first,gmail_client_id='123-web',support_email='other@example.test')
        with patch.object(main,'get_settings',return_value=first):
            gmail_quota.record(refusal('userRateLimitExceeded'),'get_profile')
            self.assertGreaterEqual(gmail_quota.remaining(),124)
        with patch.object(main,'get_settings',return_value=second):
            self.assertEqual(gmail_quota.remaining(),0)
            with self.assertLogs('app.gmail_quota') as logs:
                gmail_quota.record(refusal('rateLimitExceeded',240,'Quota per project exceeded'),'fetch_thread_context')
            self.assertNotIn('private-id',str(logs.output))
            self.assertIn('provider_scope_hint=project provider_retry_after_header_s=240', str(logs.output))
        with patch.object(main,'get_settings',return_value=first):
            self.assertGreaterEqual(gmail_quota.remaining(),239)
        with patch.object(main,'get_settings',return_value=replace(second,gmail_client_id='456-web')):
            self.assertEqual(gmail_quota.remaining(),0)

    def test_limited_open_does_not_refetch_or_move_cursor(self):
        archive=mail_sync.store()
        archive.update_state(phase='incremental',history_id='98',token='c')
        self.gmail.read_review_draft.side_effect=refusal('rateLimitExceeded')
        self.gmail.archive_history_changes=MagicMock()
        for _ in range(3):
            res=self.client.get('/review/drafts/r1',headers=test_api.HEADERS)
            self.assertEqual(res.status_code,429)
            self.assertGreaterEqual(int(res.headers['retry-after']),124)
        self.gmail.read_review_draft.assert_called_once()
        asyncio.run(mail_sync.tick(force=True))
        self.gmail.archive_history_changes.assert_not_called()
        self.assertEqual(archive.state()['token'],'c')
        with patch('time.time',return_value=__import__('time').time()+130):
            self.gmail.archive_history_changes.return_value={'history_id':'100','token':''}
            asyncio.run(mail_sync.tick())
            self.gmail.archive_history_changes.assert_called_once_with('98','c')
            self.assertEqual(archive.state()['history_id'],'100')

    def test_unchanged_profile_avoids_history_list_but_still_checks_identity(self):
        mail_sync.store().update_state(phase='incremental',history_id='100',token='')
        self.gmail.get_profile=MagicMock(wraps=self.gmail.get_profile)
        self.gmail.archive_history_changes=MagicMock()
        asyncio.run(mail_sync.tick())
        self.gmail.get_profile.assert_called_once()
        self.gmail.archive_history_changes.assert_not_called()

    def test_matching_listed_history_reuses_original_changed_version_gets_fresh_body(self):
        client=object.__new__(GmailServiceClient)
        client.support_email=main.get_settings().support_email
        client.service=MagicMock()
        source=raw('t1','Stored original')
        mail_sync.save_raw(client,source)
        get=client.service.users.return_value.threads.return_value.get
        get.return_value.execute.return_value=raw('t1','New body')
        for _ in range(3):
            self.assertIn('Stored original',client.fetch_thread_context('t1','111')['turns'][0]['body'])
        get.assert_not_called()
        self.assertIn('New body',client.fetch_thread_context('t1','112')['turns'][0]['body'])
        get.assert_called_once()

    def test_scan_stops_at_first_refusal_and_keeps_remaining_page(self):
        self.gmail.fetch_thread_context=MagicMock(side_effect=refusal('rateLimitExceeded'))
        with self.assertRaises(HttpError):
            asyncio.run(main.scan_unprocessed_inbox(dict(thread_ids=['t1','t2','t3'],dry_run=True)))
        self.gmail.fetch_thread_context.assert_called_once()

    def test_generic_limit_is_per_mailbox_and_explicit_send_limit_leaves_reads_available(self):
        with patch.object(main,'get_settings',return_value=replace(main.get_settings(), support_email='log-test@example.test')), self.assertLogs('app.gmail_quota') as logs:
            generic = refusal('rateLimitExceeded')
            del generic.resp['retry-after']
            gmail_quota.record(generic, 'get_profile')
        self.assertIn('cooldown_scope=user', str(logs.output))
        self.assertIn('provider_scope_hint=unspecified provider_retry_after_header_s=None', str(logs.output))
        self.assertEqual(gmail_quota.scope(refusal('rateLimitExceeded')), 'user')
        self.assertEqual(gmail_quota.scope(refusal('domainPolicy')), '')
        denied=HttpError(Response({'status':'429','retry-after':'7200'}),
                         b'{"error":{"message":"User-rate limit exceeded (Mail sending)"}}')
        gmail_quota.record(denied,'send_review_snapshot')
        self.assertEqual(gmail_quota.remaining('read_review_draft'),0)
        self.assertGreaterEqual(gmail_quota.remaining('send_review_snapshot'),7199)
        explicit=HttpError(Response({'status':'429'}),b'{"error":{"message":"Retry after 2030-01-01T00:02:00Z"}}')
        with patch('time.time',return_value=1893456000):
            self.assertEqual(gmail_quota.retry_after(explicit),120)

    def test_fast_refusal_retains_bound_snapshot_until_cloud_recovers(self):
        self.data.update(latest_rfc_id='<m@test>',parent_rfc_id='<m@test>',
                         turns=[dict(id='m',sender='buyer@example.test',body='Help',role='customer')])
        mail_sync.store().save(self.data,dict(reply_state='pending',latest_customer_message_id='m'),[])
        archive=review_routes.archive()
        archive.event('t1','r1','generated',dict(parent_message_id='m',draft_reply='Please check the cable connection.'))
        prep=review_routes.PrepareSelected(confirmed=True,message_id='m')
        self.gmail.read_review_draft=MagicMock(side_effect=refusal('userRateLimitExceeded'))
        async def select_and_check():
            snapshots=await asyncio.gather(*(review_routes.prepare_reply('t1',prep) for _ in range(8)))
            self.assertTrue(all(s['provisional']['body']=='Please check the cable connection.' and
                                s['verification_required'] and not s['job_id'] for s in snapshots))
            self.gmail.read_review_draft.assert_not_called()
            for _ in range(3):
                with self.assertRaises(review_routes.HTTPException) as caught:
                    await review_routes.verified_draft('t1','m')
                self.assertEqual(caught.exception.status_code,429)
            self.gmail.read_review_draft.assert_called_once()
            self.assertGreaterEqual((await review_routes.prepare_reply('t1',prep))['verification_retry_after'],124)
            self.gmail.read_review_draft.side_effect=None
            self.gmail.read_review_draft.return_value={**self.data,'body':'Latest edit from Gmail'}
            with patch('time.time',return_value=time.time()+130):
                results=await asyncio.gather(*(review_routes.verified_draft('t1','m') for _ in range(3)))
                self.assertTrue(all(r['draft']['body']=='Latest edit from Gmail' for r in results))
            self.assertEqual(self.gmail.read_review_draft.call_count,2)
        asyncio.run(select_and_check())
        self.runner.process_ticket.assert_not_called()

    def test_read_identity_shared_across_concurrent_reads_and_reopening_account(self):
        from types import SimpleNamespace
        async def run():
            boxes=['a@example.test','b@example.test']
            clients=[object(),object()]
            counts=[0,0]
            async def verify(index):
                counts[index]+=1
                await asyncio.sleep(0)
                return {'emailAddress':boxes[index]}
            def account(index):
                return SimpleNamespace(get_settings=lambda:SimpleNamespace(support_email=boxes[index]),
                                       get_gmail_client=lambda:clients[index],verify_mailbox=lambda:verify(index))
            for index in (0,1,0):
                profiles=await asyncio.gather(*(review_routes.reader_identity(account(index)) for _ in range(8)))
                self.assertTrue(all(p['emailAddress']==boxes[index] for p in profiles))
            self.assertEqual(counts,[1,1])
        asyncio.run(run())

    def test_partial_history_batch_keeps_completed_thread_and_replays_only_missing_thread(self):
        client=object.__new__(GmailServiceClient)
        client.support_email=main.get_settings().support_email
        client.service=MagicMock()
        archive=mail_sync.store()
        archive.update_state(phase='incremental',history_id='98')
        client.service.users.return_value.history.return_value.list.return_value.execute.return_value={
            'history':[{'id':'111','messages':[{'threadId':'a'},{'threadId':'b'}]}],'historyId':'111'}
        requests=[]
        def batch(client,items,make,receive):
            ids=[item['id'] for item in items]
            requests.append(ids)
            if len(requests)==1:
                receive('a',raw('a','First synthetic message'),None)
                raise refusal('rateLimitExceeded')
            for tid in ids:receive(tid,raw(tid,'Remaining synthetic message'),None)
        with patch('app.gmail_batch.read_many',side_effect=batch):
            with self.assertRaises(HttpError):mail_sync.changes(client,'98')
            self.assertEqual(archive.state()['history_id'],'98')
            self.assertIsNotNone(archive.get('a'))
            self.assertIsNone(archive.get('b'))
            self.assertEqual(mail_sync.changes(client,'98')['history_id'],'111')
        self.assertEqual(requests,[['a','b'],['b']])

    def test_history_404_rebuilds_configured_recent_window_before_resuming_incremental(self):
        archive=mail_sync.store()
        archive.update_state(phase='incremental',history_id='old',token='')
        self.gmail.archive_history_changes=MagicMock(side_effect=HttpError(Response({'status':'404'}),b'{}'))
        asyncio.run(mail_sync.tick(force=True))
        self.assertEqual(archive.state()['error'],'history_expired')
        self.assertEqual(archive.state()['phase'],'recent')
        self.gmail.archive_sync_page=MagicMock(return_value={'count':0,'next_page_token':''})
        asyncio.run(mail_sync.tick(force=True))
        self.assertEqual(archive.state()['phase'],'incremental')
        self.assertNotEqual(archive.state()['history_id'],'old')
        self.gmail.archive_sync_page.assert_called_once()
        self.assertIn('after:',self.gmail.archive_sync_page.call_args.args[0])

    def test_telemetry_counts_safe_method_only(self):
        from httplib2 import Http
        from collections import Counter
        with patch.object(gmail_quota,'_http_counts',Counter()),patch.object(gmail_quota,'_window_started',time.monotonic()):
            req=gmail_quota.counted_request(Http(),lambda resp,body:None,'https://example.test/private-thread?q=private-text',
                                            methodId='gmail.users.threads.get')
            for callback in req.response_callbacks:callback(Response({'status':'403'}))
            gmail_quota.count_response('gmail.users.threads.get?private-text',429)
            self.assertEqual(gmail_quota._http_counts,{('default','gmail.users.threads.get',403):1})
