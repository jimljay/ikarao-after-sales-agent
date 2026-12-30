"""Language routing from Gmail history ingestion to the saved draft."""
import asyncio
from html import escape
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from app import inbound_drafts, main, review_routes
from app.agent_runner import AfterSalesAgentRunner
from app.llm_providers import LLMGenerationResult
from app.reply_language import check_output
import test_inbound_drafts as fixture
from test_mailbox_reply_language import REPLIES
from test_stability_backend import raw


FRENCH = "Bonjour, merci pour votre message. Je vais choisir le Break X1. Auriez vous un code promo à me partager ?"
ENGLISH_QUOTE = "On Monday, Support wrote:\nPlease let us know which model you would prefer."


class InboundLanguage(unittest.TestCase):
    ready = fixture.InboundDrafts.ready
    setUp = fixture.InboundDrafts.setUp
    tearDown = fixture.InboundDrafts.tearDown
    ingest = fixture.InboundDrafts.ingest

    def replay(self, state, latest, expected, queued=None):
        text = escape(latest + '\n' + ENGLISH_QUOTE).replace('\n', '<br>')
        thread = raw('t1', '<p>' + text + '</p>')
        thread['messages'][0]['internalDate'] = self.thread['messages'][0]['internalDate']
        self.remote.service.users().threads().get().execute.return_value = thread
        self.ingest()
        if queued is None:
            self.assertEqual(inbound_drafts.dispatch(self.ops, state), 1)
            job = self.ops.jobs()[0]
            self.assertEqual(job['payload']['reply_language'], 'auto' if 'reply_language_explicit' not in state else 'en')
        else:
            job, _ = self.ops.enqueue('inbound_draft', queued, 'already-queued-before-release')

        async def model(**kwargs):
            prompt = kwargs['user_prompt']
            if kwargs['system_instruction'].startswith('You review a human-review-only'):
                result = {'accepted': True}
            else:
                lang = 'fr' if '法语 (fr)' in prompt else 'en'
                result = {'draft_reply': REPLIES[lang], 'status_label': 'AI-Draft-Ready'}
            return LLMGenerationResult(json.dumps(result), 'fixture', 'fixture', [], [])

        generate = AsyncMock(side_effect=model)
        provider = SimpleNamespace(provider_name='fixture', supports_images=False, generate_with_tools=generate)
        with (patch.object(main, 'get_agent_runner', side_effect=lambda: AfterSalesAgentRunner(main.get_settings(), provider=provider)),
              patch('app.inquiry_resolution.resolve', AsyncMock(return_value={'models': [], 'resolution_status': 'resolved'})),
              patch('app.customer_erp.prepare', AsyncMock(return_value={'status': 'not_needed', 'orders': []}))):
            self.assertTrue(asyncio.run(main.run_one_job(job['id'])))
        self.assertEqual(len(self.gmail.created), 1, self.ops.get('job:' + job['id']))
        self.assertEqual(check_output(self.gmail.created[0]['reply_body'], expected), 'match')
        self.assertIn('code promo', generate.call_args_list[0].kwargs['user_prompt'])

    def test_legacy_english_mailbox_follows_french_without_resetting_automation(self):
        state = {**self.state, 'workbench_initialized': True, 'reply_language': 'en'}
        self.ops.update_auto_scan(self.settings.support_email, state['generation'], state)
        self.replay(state, FRENCH, 'fr')
        after = self.ops.auto_scan(self.settings.support_email)
        for field in ('enabled', 'generation', 'received_after_ms', 'interval_seconds', 'max_threads', 'reply_language'):
            self.assertEqual(after[field], state[field], field)

    def test_old_queued_default_english_is_reinterpreted_without_republishing_job(self):
        self.replay(self.state, FRENCH, 'fr', dict(
            thread_id='t1', message_id='mt1', mailbox=self.settings.support_email, mailbox_revision=0,
            auto_generation=self.state['generation'], received_after_ms=self.state['received_after_ms'],
            reply_language='en',
        ))

    def confirm_english(self):
        users = review_routes.users()
        users.setup(users.grant_setup(), 'replayAdmin', 'Replay Admin', 'isolated-testing')
        browser = TestClient(main.app, base_url='http://localhost', headers={'Origin': 'http://localhost'})
        self.addCleanup(browser.close)
        self.assertEqual(browser.post('/review/connect', json={
            'username': 'replayAdmin', 'password': 'isolated-testing',
        }).status_code, 200)
        box = browser.get('/review/mailboxes').json()['mailboxes'][0]
        changed = browser.put('/review/mailboxes/default', json={'revision': box['revision'], 'reply_language': 'en'})
        self.assertEqual(changed.status_code, 200, changed.text)
        self.assertEqual(changed.json()['mailbox']['auto_reply_language'], 'en')
        state = self.ops.auto_scan(self.settings.support_email)
        self.assertIs(state['reply_language_explicit'], True)
        self.assertEqual(state['received_after_ms'], self.state['received_after_ms'])
        return state

    def test_admin_confirmed_english_is_kept(self):
        self.replay(self.confirm_english(), FRENCH, 'en')

    def test_explicit_customer_request_takes_precedence_over_background_default(self):
        self.replay(self.confirm_english(), FRENCH + ' Pourriez-vous me répondre en français ?', 'fr')

    def test_manual_english_selection_does_not_join_an_old_job_that_now_follows_french(self):
        original = raw('t1', '<p>' + escape(FRENCH) + '</p>')
        original['messages'][0]['internalDate'] = self.thread['messages'][0]['internalDate']
        self.remote.service.users().threads().get().execute.return_value = original
        self.ingest()
        from app.inbound_drafts import key
        job, _ = self.ops.enqueue('inbound_draft', dict(
            thread_id='t1', message_id='mt1', mailbox=self.settings.support_email, mailbox_revision=0,
            auto_generation=self.state['generation'], received_after_ms=self.state['received_after_ms'],
            reply_language='en',
        ), key(self.settings.support_email, 't1', 'mt1', self.state['generation']))
        with patch.object(review_routes, 'start_selected_job'):
            following = asyncio.run(review_routes.prepare_reply('t1', review_routes.PrepareSelected(
                confirmed=True, message_id='mt1')))
            manual = asyncio.run(review_routes.prepare_reply('t1', review_routes.PrepareSelected(
                confirmed=True, message_id='mt1', reply_language='en')))
        self.assertEqual(following['job_id'], job['id'])
        self.assertNotEqual(manual['job_id'], job['id'])
        self.assertEqual(self.ops.get('job:' + manual['job_id'])['payload']['reply_language'], 'en')

    def test_reopen_old_english_warns_without_overwriting_and_keeps_a_confirmed_choice(self):
        history = review_routes.archive()
        english = REPLIES['en']
        view = dict(id='saved', thread_id='t1', latest_customer_message_id='mt1', latest_message_id='mt1',
                    body=english, turns=[dict(id='mt1', role='customer', sender='fixture@example.test', body=FRENCH)])
        history.save_thread(view)
        data = dict(parent_message_id='mt1', requested_language='en', draft_reply=english)
        for explicit, expected in [(False, 'fr'), (True, 'en')]:
            with self.subTest(confirmed=explicit):
                if explicit:
                    data['reply_language_explicit'] = True
                history.event('t1', 'saved', 'generated', data)
                result = asyncio.run(review_routes.draft_details(view))
                self.assertEqual(result['editor_body'], english)
                self.assertEqual(result['target_reply_language'], expected)
                self.assertIs(result['language_mismatch'], not explicit)
        self.assertFalse(self.gmail.created)
        self.runner.process_ticket.assert_not_awaited()
