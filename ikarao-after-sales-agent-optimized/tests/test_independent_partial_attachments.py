"""Partial attachment reads leave grounded drafts and manual work usable."""
import asyncio
import io
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import test_api
import test_workbench
from app import main, review_routes
from app.document_reading import enrich, prepare_context


class IndependentPartialAttachments(unittest.TestCase):
    ready = test_api.TestAPI.ready
    setUp = test_workbench.TestWorkbench.setUp
    tearDown = test_workbench.TestWorkbench.tearDown

    def test_body_and_readable_image_survive_an_unread_mov(self):
        from PIL import Image
        image = io.BytesIO()
        Image.new('RGB', (120, 60), 'white').save(image, format='PNG')
        context = self.gmail.contexts['t1']
        context['turns'][0]['body'] = 'The microphone buzzes when powered on. I supplied an image and a video.'
        context['attachments'] = [
            {'message_id': 'm1', 'index': 0, 'filename': 'label.png', 'mime_type': 'image/png'},
            {'message_id': 'm1', 'index': 1, 'filename': 'demo.mov', 'mime_type': 'video/quicktime'}]
        self.gmail.prepare_document_files = MagicMock(return_value=[
            {**context['attachments'][0], 'data': image.getvalue()},
            {**context['attachments'][1], 'read_error': {'status': 'unsupported', 'error': 'Manual video review required'}}])
        with patch('app.document_reading.ocr_image', return_value={
                'text': 'Printed label: CODE E42', 'engine': 'synthetic-ocr', 'confidence': .99}):
            result = asyncio.run(main.handle_thread('t1'))
        self.assertEqual(result['action'], 'draft_created')
        payload = self.runner.process_ticket.call_args.args[0]
        self.assertIn('buzzes', payload['turns'][0]['body'])
        self.assertIn('CODE E42', payload['attachment_text'])
        self.assertEqual([r['status'] for r in payload['attachment_readings']], ['read', 'unsupported'])
        self.assertEqual(len(self.gmail.created), 1)

    def test_slow_attachment_preserves_known_image_reading_and_video_limit(self):
        from app.document_reading import enrich_for_draft

        image = {'filename': 'label.png', 'mime_type': 'image/png', 'message_id': 'm1', 'index': 0}
        video = {'filename': 'clip.mov', 'mime_type': 'video/quicktime', 'message_id': 'm1', 'index': 1}
        pdf = {'filename': 'receipt.pdf', 'mime_type': 'application/pdf', 'message_id': 'm1', 'index': 2}
        context = {'thread_id': 'review-slow-mixed', 'latest_message_id': 'm1',
                   'attachments': [image, video, pdf],
                   'attachment_readings': [{**image, 'status': 'read', 'text': 'Label shows E42'}]}

        async def run():
            done = asyncio.Event()

            async def slow(original):
                await done.wait()
                return {**original, 'attachment_text': 'Label shows E42'}

            with patch('app.document_reading.enrich', side_effect=slow), \
                    patch('app.document_reading.DRAFT_READING_BUDGET', .01):
                try:
                    result = await enrich_for_draft(context)
                    by_index = {row['index']: row for row in result['attachment_readings']}
                    self.assertEqual(by_index[0]['status'], 'read')
                    self.assertIn('E42', result['attachment_text'])
                    self.assertEqual(by_index[1]['status'], 'unsupported')
                    self.assertEqual(by_index[2]['status'], 'pending')
                finally:
                    done.set()
                    await asyncio.sleep(0)

        asyncio.run(run())

    def test_video_metadata_does_not_cause_an_unnecessary_gmail_download(self):
        context = {'thread_id': 't1', 'attachments': [
            {'message_id': 'm1', 'index': 0, 'filename': 'only.mov', 'mime_type': 'video/quicktime'}]}
        with patch('app.review_attachments.read_attachment') as download:
            result = prepare_context(object(), context)
        download.assert_not_called()
        self.assertEqual(result[0]['read_error']['status'], 'unsupported')

    def test_only_video_can_prepare_a_safe_draft(self):
        context = self.gmail.contexts['t1']
        context['turns'][0]['body'] = 'Please see the attached video.'
        context['attachments'] = [{'message_id': 'm1', 'index': 0, 'filename': 'only.mov', 'mime_type': 'video/quicktime'}]
        self.gmail.prepare_document_files = MagicMock(return_value=[
            {**context['attachments'][0], 'read_error': {'status': 'unsupported', 'error': 'Not inspected'}}])
        self.runner.process_ticket.return_value = {'draft_reply': 'Thank you for the attachment. Could you describe the issue?',
            'status_label': 'AI-Escalation', 'detected_category': 'manual-review', 'processing_error': False}
        expected = ('Hi Alex,\n\nThank you for the attachment.\n\nCould you describe the issue?'
                    '\n\nBest regards,\nIkarao Team')
        result = asyncio.run(main.handle_thread('t1'))
        self.assertEqual(result['action'], 'draft_created')
        self.assertEqual(self.gmail.created[0]['reply_body'], expected)

    def test_retry_completion_does_not_overwrite_a_saved_manual_reply(self):
        context = self.gmail.contexts['t1']
        context['attachments'] = [{'message_id': 'm1', 'index': 0, 'filename': 'details.txt', 'mime_type': 'text/plain'}]
        self.gmail.prepare_document_files = MagicMock(return_value=[
            {**context['attachments'][0], 'read_error': {'status': 'retryable_error', 'error': 'Temporary read failure'}}])
        made = asyncio.run(main.handle_thread('t1'))
        self.assertEqual(made['action'], 'draft_created')
        self.data['id'] = made['draft_id']
        saved = self.client.put('/review/drafts/' + made['draft_id'], headers=test_api.HEADERS,
                                json={'revision': self.data['revision'], 'body': 'HUMAN reply must remain unchanged.'})
        self.assertEqual(saved.status_code, 200, saved.text)
        writes = self.gmail.update_review_draft.call_count
        self.gmail.prepare_document_files.return_value = [{**context['attachments'][0], 'data': b'Confirmed text: CODE E42'}]
        read = asyncio.run(enrich(context))
        self.assertIn('CODE E42', read['attachment_text'])
        self.assertEqual(self.gmail.update_review_draft.call_count, writes)
        from app.mail_display import with_display_fields
        self.assertEqual(with_display_fields(self.data)['reply_body'], 'HUMAN reply must remain unchanged.')
        self.assertEqual(self.data['body'], 'HUMAN reply must remain unchanged.')
        self.assertEqual(asyncio.run(main.handle_thread('t1'))['action'], 'skipped')
        self.assertEqual(len(self.gmail.created), 1)

    def test_existing_manual_draft_is_reused_without_model_or_attachment_work(self):
        context = self.gmail.contexts['t1']
        context['attachments'] = [{'message_id': 'm1', 'index': 0, 'filename': 'only.mov', 'mime_type': 'video/quicktime'}]
        self.gmail.find_workbench_draft = MagicMock(return_value={**self.data, 'attachments_processed': False})
        self.gmail.prepare_document_files = MagicMock()
        result = asyncio.run(main.handle_thread('t1', workbench_prepare=True, expected_message_id='m-t1'))
        self.assertEqual(result['action'], 'draft_available')
        self.gmail.prepare_document_files.assert_not_called()
        self.runner.process_ticket.assert_not_called()
        self.gmail.update_review_draft.assert_not_called()

    def test_unread_attachment_does_not_block_human_preview_and_mock_send(self):
        review_routes.archive().event('t1', 'r1', 'generated', {
            'attachment_readings': [{'filename': 'only.mov', 'status': 'unsupported', 'message_id': 'm1'}]})
        saved = self.client.put('/review/drafts/r1', headers=test_api.HEADERS,
                                json={'revision': self.data['revision'], 'body': 'A human reviewed and edited this reply.'})
        self.assertEqual(saved.status_code, 200, saved.text)
        preview = self.client.post('/review/drafts/r1/prepare-send', headers=test_api.HEADERS,
                                  json={'revision': self.data['revision'], 'thread_revision': test_workbench.THREAD})
        self.assertEqual(preview.status_code, 200, preview.text)
        sent = self.client.post('/review/drafts/r1/send', headers=test_api.HEADERS,
                               json={'token': preview.json()['token'], 'confirmed': True})
        self.assertEqual(sent.status_code, 200, sent.text)
        self.gmail.send_review_snapshot.assert_called_once()  # FakeGmail only.
        self.gmail.send_review_draft.assert_not_called()


class IndependentUnreadContentGuard(unittest.TestCase):
    ready = test_api.TestAPI.ready
    setUp = test_api.TestAPI.setUp
    tearDown = test_api.TestAPI.tearDown

    def test_actual_agent_removes_fabricated_video_observations(self):
        from app.agent_runner import AfterSalesAgentRunner
        from app.llm_providers import LLMGenerationResult
        calls = []
        grounded = 'Thank you for the description and attachment. We can work from the details in your message.'
        async def generate(**kwargs):
            calls.append(kwargs)
            data = ({'draft_reply': 'After watching the MOV, I can hear a faulty microphone.', 'status_label': 'AI-Draft-Ready'}
                    if len(calls) == 1 else {'accepted': False, 'revised_reply': grounded})
            return LLMGenerationResult(json.dumps(data), 'fake', 'fake', [], [])
        provider = SimpleNamespace(provider_name='fake', supports_images=False, generate_with_tools=generate)
        context = {'thread_id': 't1', 'sender': 'buyer@example.test', 'sender_email': 'buyer@example.test',
                   'turns': [{'id': 'm1', 'role': 'customer', 'sender': 'buyer@example.test',
                              'body': 'The microphone buzzes. I attached a video.'}], 'attachments': [],
                   'attachment_readings': [{'filename': 'only.mov', 'status': 'unsupported', 'message_id': 'm1'}]}
        with patch('app.inquiry_resolution.resolve', AsyncMock(return_value={'models': [], 'status': 'unknown',
                'resolution_status': 'resolved', 'relevant_facts': []})), \
                patch('app.customer_erp.prepare', AsyncMock(return_value={'status': 'not_needed', 'orders': []})):
            result = asyncio.run(AfterSalesAgentRunner(self.settings, provider=provider).process_ticket(context))
        self.assertEqual(result['draft_reply'], grounded)
        self.assertFalse(result['processing_error'])
        self.assertEqual(calls[-1]['tools'], [])
