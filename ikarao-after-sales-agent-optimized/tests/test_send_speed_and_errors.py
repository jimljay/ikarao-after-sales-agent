"""Offline coverage for the human send path and Gmail worker transports."""
import base64
import gzip
import hashlib
import http.client
import os
import ssl
import threading
import time
import unittest
from email.message import EmailMessage
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from fastapi import HTTPException
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from app import diagnostics, gmail_scheduler, main, review_mail, review_routes, stability, workbench_channels
from app.gmail_client import GmailServiceClient, _NoPostRetryHttp
from tests import test_api


def offline_client():
    # Bypass OAuth and discovery, retaining the real review and MIME adapters.
    client = GmailServiceClient.__new__(GmailServiceClient)
    client.service = Mock()
    client.support_email = 'support@ikarao.com'
    return client


def message(mid, header='Message-ID', labels=('INBOX',)):
    headers = [{'name': header, 'value': f'<{mid}@example.com>'}] if header else []
    return {'id': mid, 'labelIds': list(labels), 'payload': {'headers': headers}}


PRIVATE_TEXT = 'private@example.invalid https://example.invalid/?token=synthetic-secret'
REQUEST_ID = r'^req-[0-9a-f]{8}$'


def assert_error_response(case, response, status, code):
    case.assertEqual(response.status_code, status, response.text)
    case.assertRegex(response.headers['X-Request-Id'], REQUEST_ID)
    case.assertEqual(response.headers['X-Error-Code'], code)
    body = response.json()
    case.assertEqual(set(body), {'detail'})
    return body['detail']


class TestErrorCodes(unittest.TestCase):
    def test_connection_reset_message_is_localized_and_private(self):
        for error in (BrokenPipeError, ConnectionResetError, ssl.SSLEOFError):
            with self.subTest(error=error):
                safe = diagnostics.safe_error(error())
                self.assertEqual(safe['code'], 'GMAIL_CONNECTION_RESET')
                self.assertRegex(safe['message'], r'[\u4e00-\u9fff]')
                self.assertEqual(diagnostics.safe_error(error(PRIVATE_TEXT)), safe)

    def test_response_code_priority(self):
        headers = {'x-ERROR-code': 'EXPLICIT_1', 'X-Send-State': 'draft-changed',
                   'x-mailbox-state': 'login required'}
        detail = {'code': '  draft..revision / 2  ', 'message': PRIVATE_TEXT}
        derive = diagnostics.error_code_for_response
        self.assertEqual(derive(409, detail, headers), 'EXPLICIT_1')
        del headers['x-ERROR-code']
        self.assertEqual(derive(409, detail, headers), 'DRAFT_REVISION_2')
        self.assertEqual(derive(409, {'code': '?!'}, headers), 'SEND_DRAFT_CHANGED')
        headers['X-Send-State'] = '---'
        self.assertEqual(derive(409, None, headers), 'MAILBOX_LOGIN_REQUIRED')
        headers['x-mailbox-state'] = ''
        self.assertEqual(derive(409, PRIVATE_TEXT, headers), 'CONFLICT')

    def test_invalid_explicit_codes_are_discarded_in_full(self):
        for raw in ('BAD CODE', ' PADDED ', 'BAD-CODE', 'lowercase', 'A' * 65, 123,
                    'private@example.invalid', 'https://example.invalid', 'Bearer synthetic-secret'):
            with self.subTest(raw=raw):
                headers = {'X-Error-Code': raw}
                self.assertEqual(diagnostics.error_code_for_response(404, headers=headers), 'NOT_FOUND')
                self.assertEqual(diagnostics.error_code_for_response(404, {'code': 'gone'}, headers), 'GONE')
        self.assertEqual(diagnostics.error_code_for_response(404, headers={'X-Error-Code': 'A' * 64}), 'A' * 64)

    def test_sanitized_codes_include_prefix_in_length_limit(self):
        raw = ' /临时..bad-status 42/' + 'a' * 80
        for prefix, detail, headers in (
            ('', {'code': raw}, {}),
            ('SEND_', None, {'X-Send-State': raw}),
            ('MAILBOX_', None, {'X-Mailbox-State': raw}),
        ):
            with self.subTest(prefix=prefix):
                code = diagnostics.error_code_for_response(409, detail, headers)
                self.assertRegex(code, r'^[A-Z0-9_]{1,64}$')
                self.assertEqual(code, (prefix + 'BAD_STATUS_42_' + 'A' * 80)[:64])

    def test_status_fallbacks_ignore_free_text(self):
        for status, code in (
            (401, 'AUTH_REQUIRED'), (403, 'FORBIDDEN'), (404, 'NOT_FOUND'), (409, 'CONFLICT'),
            (413, 'HTTP_413'), (422, 'VALIDATION_ERROR'), (429, 'RATE_LIMITED'),
            (502, 'UPSTREAM_502'), (503, 'UPSTREAM_503'), (504, 'UPSTREAM_504'),
        ):
            with self.subTest(status=status):
                self.assertEqual(diagnostics.error_code_for_response(status, PRIVATE_TEXT), code)


class TestResponseDiagnostics(unittest.TestCase):
    def setUp(self):
        test_api.TestAPI.setUp(self)
        self.addCleanup(test_api.TestAPI.tearDown, self)
        test_api.TestAPI.ready(self)
        self.enterContext(patch.dict(os.environ, {}, clear=True))

    def test_success_auth_and_missing_route(self):
        response = self.client.get('/healthz')
        self.assertEqual(response.status_code, 200)
        self.assertRegex(response.headers['X-Request-Id'], REQUEST_ID)
        self.assertNotIn('X-Error-Code', response.headers)
        response = self.client.post('/review/connect', headers={'Origin': 'http://testserver'},
                                    json={'bootstrap': 'invalid'})
        self.assertEqual(assert_error_response(self, response, 401, 'AUTH_REQUIRED'),
                         '初始化链接已过期，请重新运行启动脚本。')
        response = self.client.get('/missing-route')
        self.assertEqual(assert_error_response(self, response, 404, 'NOT_FOUND'), 'Not Found')

    def test_structured_http_detail_and_validation_list(self):
        response = self.client.get('/jobs')
        self.assertEqual(assert_error_response(self, response, 401, 'INVALID_SECRET'),
                         {'code': 'invalid_secret', 'message': '请填写正确的 x-cron-secret。'})
        response = self.client.get('/review/drafts?scope=invalid', headers=test_api.HEADERS)
        detail = assert_error_response(self, response, 422, 'VALIDATION_ERROR')
        self.assertIsInstance(detail, list)
        self.assertEqual(detail[0]['loc'], ['query', 'scope'])
        self.assertEqual(detail[0]['type'], 'literal_error')

    def test_limit_body_rejection_has_diagnostics(self):
        response = self.client.post('/debug/simulate', content=b'x' * (22 * 1024 * 1024 + 1))
        self.assertEqual(assert_error_response(self, response, 413, 'HTTP_413'), '请求体不能超过22MB。')

    def test_invalid_explicit_code_cannot_bypass_handler_or_middleware(self):
        detail = {'code': 'draft-conflict'}
        for raw in (PRIVATE_TEXT, '非法错误码'):
            with self.subTest(raw=raw):
                exc = HTTPException(409, detail=detail, headers={'X-Error-Code': raw, 'X-Send-State': 'changed'})
                self.gmail.read_review_draft = Mock(side_effect=exc)
                response = self.client.get('/review/drafts/r1', headers=test_api.HEADERS)
                self.assertEqual(assert_error_response(self, response, 409, 'DRAFT_CONFLICT'), detail)
        # Direct ASGI responses (like LimitBody) skip the HTTPException handler.
        headers = {'X-Error-Code': PRIVATE_TEXT, 'X-Send-State': 'changed'}
        direct = JSONResponse({'detail': 'changed'}, status_code=409, headers=headers)
        response = TestClient(main.RequestDiagnostics(direct)).get('/')
        self.assertEqual(assert_error_response(self, response, 409, 'SEND_CHANGED'), 'changed')

    def test_gmail_http_errors_preserve_detail_and_retry_header(self):
        for status, code, detail in (
            (404, 'GMAIL_NOT_FOUND', '邮件或草稿已不存在，请刷新列表。'),
            (429, 'GMAIL_RATE_LIMITED', 'Gmail 暂时限流，请等待后核对操作结果。'),
        ):
            with self.subTest(status=status):
                error = RuntimeError(PRIVATE_TEXT)
                error.resp = SimpleNamespace(status=status)
                self.gmail.read_review_draft = Mock(side_effect=error)
                response = self.client.get('/review/drafts/r1', headers=test_api.HEADERS)
                self.assertEqual(assert_error_response(self, response, status, code), detail)
                if status == 429:
                    self.assertGreater(int(response.headers['Retry-After']), 0)

    def test_gmail_failure_and_retry_logs_match_response_request_id(self):
        vendor_error = type('Vendor.Failure-' + 'x' * 80, (Exception,), {})
        for error, code in (
            (BrokenPipeError, 'GMAIL_CONNECTION_RESET'),
            (ConnectionResetError, 'GMAIL_CONNECTION_RESET'),
            (ssl.SSLEOFError, 'GMAIL_CONNECTION_RESET'),
            (TimeoutError, 'GMAIL_TIMEOUT'),
            (RuntimeError, 'GMAIL_RUNTIMEERROR'),
            (vendor_error, ('GMAIL_VENDOR_FAILURE_' + 'X' * 80)[:64]),
        ):
            with self.subTest(error=error):
                self.gmail.read_review_draft = Mock(side_effect=error(PRIVATE_TEXT))
                with self.assertLogs('ikarao', 'WARNING') as logs:
                    response = self.client.get('/review/drafts/r1', headers=test_api.HEADERS)
                detail = assert_error_response(self, response, 502, code)
                self.assertEqual(detail, diagnostics.safe_error(error()))
                rid = response.headers['X-Request-Id']
                expected = [review_routes.logger.name]
                if code == 'GMAIL_CONNECTION_RESET':
                    expected.insert(0, main.logger.name)
                self.assertEqual([record.name for record in logs.records], expected)
                for record in logs.records:
                    self.assertIn(f'req={rid}', record.getMessage().split())
                for marker in ('private@example.invalid', 'https://', 'synthetic-secret'):
                    self.assertNotIn(marker, response.text + str(response.headers) + str(logs.output))


class TestThreadRevisionLight(unittest.TestCase):
    def test_matches_full_conversation_and_ordered_non_draft_ids(self):
        client = offline_client()
        get = client.service.users().threads().get
        draft = message('d1', labels=('INBOX', 'DRAFT'))
        first = message('m2')
        last = message('m1', 'message-id', ('SENT',))
        for messages, ids, rfc_id in (
            ([first, draft], b'm2', '<m2@example.com>'),
            ([first, draft, last, message('d2', labels=('DRAFT',))], b'm2\x00m1', '<m1@example.com>'),
            ([first, message('m3', None)], b'm2\x00m3', ''),
            ([draft], b'', ''),
            ([], b'', ''),
        ):
            with self.subTest(messages=[m['id'] for m in messages]):
                thread = {'messages': messages}
                get.return_value.execute.return_value = thread
                full = review_mail.conversation_from_raw(client, thread)
                light = review_mail._thread_revision_light(client, 't1')
                self.assertEqual(get.call_args.kwargs['format'], 'metadata')
                self.assertEqual(get.call_args.kwargs['metadataHeaders'], ['Message-ID'])
                self.assertEqual(full['thread_revision'], hashlib.sha256(ids).hexdigest())
                self.assertEqual(full['latest_rfc_id'], rfc_id)
                self.assertEqual(light['thread_revision'], full['thread_revision'])
                self.assertEqual(light['latest_rfc_id'], full['latest_rfc_id'])
                self.assertIs(light['thread_has_messages'], bool(ids))
                self.assertEqual(light['turns'], [])

    def test_missing_parent_is_a_conflict_but_other_errors_propagate(self):
        client = offline_client()
        execute = client.service.users().threads().get.return_value.execute
        error = RuntimeError('synthetic Gmail error')
        error.resp = SimpleNamespace(status=404)
        execute.side_effect = error
        with self.assertRaises(review_mail.ReviewConflict) as caught:
            review_mail._thread_revision_light(client, 't1')
        self.assertEqual(str(caught.exception), '草稿仍在，但暂时无法核对所属会话，未创建新草稿。')
        error.resp.status = 503
        with self.assertRaises(RuntimeError) as caught:
            review_mail._thread_revision_light(client, 't1')
        self.assertIs(caught.exception, error)


class TestSendSnapshot(unittest.TestCase):
    def setUp(self):
        test_api.TestAPI.setUp(self)
        self.addCleanup(test_api.TestAPI.tearDown, self)
        test_api.TestAPI.ready(self)
        self.enterContext(patch.dict(os.environ, {'HUMAN_SEND_ENABLED': 'true'}, clear=True))
        self.gmail = offline_client()
        self.enterContext(patch.object(main, '_gmail_client', self.gmail))
        users = self.gmail.service.users()
        users.getProfile.return_value.execute.return_value = {'emailAddress': self.settings.support_email}
        self.drafts = users.drafts()
        self.threads = users.threads()
        mail = EmailMessage()
        mail['From'] = self.settings.support_email
        mail['To'] = 'original@example.com'
        mail['Subject'] = 'Original subject'
        mail['X-Ikarao-Draft-Source'] = 'new-mail-v1'
        mail['X-Ikarao-Channel'] = 'official'
        mail.set_content('Original body')
        raw = base64.urlsafe_b64encode(mail.as_bytes()).decode()
        draft = {'id': 'r1', 'message': {'id': 'dm1', 'threadId': 't1', 'raw': raw}}
        self.drafts.get.return_value.execute.return_value = draft
        self.drafts.send.return_value.execute.return_value = {'id': 'sent1', 'threadId': 't1'}
        self.threads.get.return_value.execute.return_value = {'messages': []}
        self.payload = dict(revision=review_mail._revision(draft), thread_revision=hashlib.sha256(b'').hexdigest(),
                            to='edited@example.com', subject='Edited subject', body='Edited body')

    def prepare(self):
        response = self.client.post('/review/drafts/r1/prepare-send', headers=test_api.HEADERS, json=self.payload)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()['token']

    def confirm(self, token):
        return self.client.post('/review/drafts/r1/send', headers=test_api.HEADERS,
                                json={'token': token, 'confirmed': True})

    def test_superseded_and_expired_previews_keep_send_state_and_detail(self):
        first = self.prepare()
        current = self.prepare()
        response = self.confirm(first)
        self.assertEqual(assert_error_response(self, response, 409, 'SEND_CHANGED'),
                         '预览或草稿已经变化，请重新审核。')
        self.assertEqual(response.headers['X-Send-State'], 'changed')
        with patch('app.operations.time', wraps=time) as clock:
            clock.time.return_value = time.time() + 301
            response = self.confirm(current)
        self.assertEqual(assert_error_response(self, response, 409, 'SEND_EXPIRED'),
                         '发送预览已过期，请重新预览。')
        self.assertEqual(response.headers['X-Send-State'], 'expired')
        self.drafts.send.assert_not_called()

    def test_prepare_reads_raw_draft_and_full_thread_once(self):
        self.prepare()
        self.drafts.get.assert_called_once_with(userId='me', id='r1', format='raw')
        self.threads.get.assert_called_once_with(userId='me', id='t1', format='full')
        self.drafts.send.assert_not_called()
        self.drafts.update.assert_not_called()

    def test_existing_message_locks_each_header_even_with_matching_approval(self):
        self.threads.get.return_value.execute.return_value = {'messages': [message('m1')]}
        view = self.gmail.read_review_draft_light('r1')
        self.assertTrue(view['new_mail'])
        self.assertEqual(view['turns'], [])
        self.assertIs(view['thread_has_messages'], True)
        self.assertFalse(workbench_channels.official(view))
        with self.assertRaises(HTTPException) as caught:
            workbench_channels.require_source(view, {'role': 'staff'})
        self.assertEqual(caught.exception.status_code, 409)

        # Match both live revisions so a stale-preview rejection cannot hide a broken header guard.
        for field in ('to', 'subject'):
            with self.subTest(field=field):
                args = (self.gmail, 'r1', view['revision'], view['thread_revision'])
                snapshot = review_mail.prepare_snapshot(*args, self.payload['body'],
                                                        {'envelope': {field: self.payload[field]}})
                dispatch = Mock(return_value=True)
                token = review_mail.send_boundary.set({'approved_view': snapshot['view'], 'dispatch': dispatch})
                try:
                    with self.assertRaisesRegex(review_mail.ReviewConflict, '收件人或主题不匹配'):
                        review_mail.send_snapshot(*args, snapshot['raw'])
                finally:
                    review_mail.send_boundary.reset(token)
                self.assertEqual(self.threads.get.call_args.kwargs['format'], 'metadata')
                dispatch.assert_not_called()
                self.drafts.send.assert_not_called()

    def test_empty_thread_allows_approved_header_edits_through_send(self):
        view = self.gmail.read_review_draft_light('r1')
        self.assertTrue(view['new_mail'])
        self.assertEqual(view['turns'], [])
        self.assertIs(view['thread_has_messages'], False)
        self.assertTrue(workbench_channels.official(view))
        workbench_channels.require_source(view, {'role': 'staff'})
        token = self.prepare()
        self.threads.get.reset_mock()
        # The post-send mirror refresh has its own full read outside the two send checks.
        with patch.object(self.gmail, 'read_archived_thread') as refresh:
            response = self.confirm(token)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['status'], 'sent')
        refresh.assert_called_once_with('t1')
        self.assertEqual([c.kwargs['format'] for c in self.threads.get.call_args_list], ['metadata', 'metadata'])
        self.drafts.send.assert_called_once()
        self.drafts.send.return_value.execute.assert_called_once()
        sent = review_mail.checked_message(self.drafts.send.call_args.kwargs['body']['message']['raw'])
        self.assertEqual(sent['To'], self.payload['to'])
        self.assertEqual(sent['Subject'], self.payload['subject'])
        self.drafts.update.assert_not_called()

    def test_message_arriving_after_preview_blocks_confirmation(self):
        token = self.prepare()
        self.threads.get.return_value.execute.return_value = {'messages': [message('m1')]}
        response = self.confirm(token)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.headers['X-Send-State'], 'changed')
        self.assertEqual(self.threads.get.call_args.kwargs['format'], 'metadata')
        self.drafts.send.assert_not_called()


class TestNoPostRetryHttp(unittest.TestCase):
    def setUp(self):
        self.http = _NoPostRetryHttp()
        self.url = 'https://example.invalid/messages'
        self.conn = Mock(sock=None)
        self.http.connections['https:example.invalid'] = self.conn
        self.disconnect = http.client.RemoteDisconnected('Remote end closed connection without response')
        self.response = Mock(spec=http.client.HTTPResponse, status=200, reason='OK', version=11)
        self.response.getheaders.return_value = [('Content-Encoding', 'gzip')]
        self.response.read.return_value = gzip.compress(b'ok')

    def test_post_308_returns_without_replay_and_restores_redirects(self):
        location = self.url + '/redirected'
        self.response.status = 308
        self.response.reason = 'Permanent Redirect'
        self.response.getheaders.return_value = [('Location', location)]
        self.response.read.return_value = b''
        self.conn.getresponse.return_value = self.response

        self.assertIs(self.http.follow_redirects, True)
        with patch.object(self.http, '_conn_request', wraps=self.http._conn_request) as conn_request:
            response, content = self.http.request(self.url, method='POST', body=b'message')

        conn_request.assert_called_once()
        self.conn.request.assert_called_once()
        self.assertEqual(self.conn.request.call_args.args[:3], ('POST', '/messages', b'message'))
        self.assertEqual((response.status, response['location'], content), (308, location, b''))
        self.assertIs(self.http.follow_redirects, True)

    def test_post_disconnect_closes_without_replay(self):
        self.conn.getresponse.side_effect = [self.disconnect, self.response]
        with self.assertRaises(http.client.RemoteDisconnected) as raised:
            self.http.request(self.url, method='POST', body=b'message')
        self.assertIs(raised.exception, self.disconnect)
        self.conn.request.assert_called_once()
        self.conn.getresponse.assert_called_once_with()
        self.conn.close.assert_called_once_with()

    def test_get_retries_disconnect_and_returns_second_response(self):
        self.conn.getresponse.side_effect = [self.disconnect, self.response]
        response, content = self.http.request(self.url, method='GET')
        self.assertEqual(self.conn.request.call_count, 2)
        self.assertEqual(self.conn.getresponse.call_count, 2)
        self.assertEqual((response.status, content), (200, b'ok'))

    def test_post_reads_and_decompresses_once(self):
        self.conn.getresponse.return_value = self.response
        response, content = self.http.request(self.url, method='POST', body=b'message')
        self.conn.connect.assert_called_once_with()
        self.conn.request.assert_called_once()
        self.response.read.assert_called_once_with()
        self.assertEqual((response.status, content), (200, b'ok'))

    def test_gmail_transports_use_single_attempt_writes(self):
        with patch('googleapiclient.discovery.build') as build, patch('app.document_reading.prepare_context'):
            gmail = GmailServiceClient('client', 'secret', 'refresh')
            gmail.worker_client('interactive')
            gmail.prepare_document_files({})
        self.assertEqual(build.call_count, 3)
        for invocation in build.call_args_list:
            transport = invocation.kwargs['http'].http
            self.assertIsInstance(transport, _NoPostRetryHttp)
            self.assertEqual(transport.timeout, 30)


class TestGmailTransport(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.gmail = offline_client()
        self.gmail._worker_clients = threading.local()
        self.worker = Mock(spec=GmailServiceClient)
        self.gmail.worker_client = Mock(return_value=self.worker)
        self.gmail.reset_worker_client = Mock(wraps=self.gmail.reset_worker_client)
        self.enterContext(patch.object(main, 'get_gmail_client', return_value=self.gmail))
        self.enterContext(patch.object(main, 'get_settings', return_value=SimpleNamespace(
            operations_db_path=':memory:', support_email=self.gmail.support_email)))
        self.enterContext(patch.object(main.gmail_quota, 'check'))

    async def test_read_retries_once_with_sanitized_warning(self):
        for error in (BrokenPipeError, ConnectionResetError, ssl.SSLEOFError):
            with self.subTest(error=error):
                self.gmail.worker_client.reset_mock()
                self.gmail.reset_worker_client.reset_mock()
                self.worker.get_profile.reset_mock()
                profile = {'emailAddress': self.gmail.support_email}
                self.worker.get_profile.side_effect = [error('private@example.com'), profile]
                with self.assertLogs(main.logger, 'WARNING') as logs:
                    self.assertEqual(await main.gmail_call('get_profile'), profile)
                self.assertEqual(self.worker.get_profile.call_count, 2)
                self.assertEqual(self.gmail.worker_client.call_args_list, [call('interactive')] * 2)
                self.gmail.reset_worker_client.assert_called_once_with('interactive')
                self.assertEqual(len(logs.records), 1)
                self.assertRegex(logs.records[0].getMessage(),
                                 rf'^Retrying Gmail read method=get_profile exc={error.__name__} req=[0-9a-f]{{32}}$')
                self.assertNotIn('private@example.com', logs.output[0])

    async def test_second_read_failure_is_reset_and_propagated(self):
        self.worker.get_profile.side_effect = [BrokenPipeError(), ConnectionResetError()]
        with self.assertLogs(main.logger, 'WARNING') as logs, self.assertRaises(ConnectionResetError):
            await main.gmail_call('get_profile')
        self.assertEqual(len(logs.records), 1)
        self.assertEqual(self.worker.get_profile.call_count, 2)
        self.assertEqual(self.gmail.reset_worker_client.call_args_list, [call('interactive')] * 2)

    async def test_broken_pipe_on_send_resets_without_retry(self):
        self.worker.send_review_snapshot.side_effect = BrokenPipeError()
        args = ('r1', 'a' * 64, 'b' * 64, 'synthetic')
        with self.assertRaises(BrokenPipeError):
            await main.gmail_call('send_review_snapshot', *args)
        self.worker.send_review_snapshot.assert_called_once_with(*args)
        self.gmail.reset_worker_client.assert_called_once_with('interactive')

    async def test_scan_reads_use_separate_transport_lock_and_worker(self):
        for background, lane, expected in (
            (True, 'interactive', 'auto_scan'),
            (False, 'auto_scan', 'auto_scan'),
            (False, 'interactive', 'interactive'),
        ):
            bg_token = stability.background.set(background)
            lane_token = gmail_scheduler.lane.set(lane)
            try:
                for method, args in (
                    ('thread_has_draft_for_rfc_id', ('t1', '<m1@example.com>')),
                    ('get_latest_message_id', ('t1',)),
                    ('find_workbench_draft', ('t1', '<m1@example.com>')),
                ):
                    with self.subTest(background=background, lane=lane, method=method):
                        self.gmail.worker_client.reset_mock()
                        with patch.object(main, 'transport_lock', wraps=main.transport_lock) as lock:
                            await main.gmail_call(method, *args)
                        lock.assert_called_once_with(expected)
                        self.gmail.worker_client.assert_called_once_with(expected)
            finally:
                gmail_scheduler.lane.reset(lane_token)
                stability.background.reset(bg_token)
