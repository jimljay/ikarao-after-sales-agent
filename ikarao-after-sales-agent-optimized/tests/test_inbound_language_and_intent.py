"""Combined language, intent and persistence acceptance with synthetic Gmail and model doubles."""
import asyncio
from html import escape
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from app import inbound_drafts, main, review_routes
from app.agent_runner import AfterSalesAgentRunner
from app.llm_providers import LLMGenerationResult
from app.reply_language import check_output
import test_inbound_drafts as fixture
from test_stability_backend import raw


CHOICE = 'Je vais choisir le Break X1.'
QUESTION = 'Auriez vous un code promo à me partager ?'
APPROVED_TEXT = (
    'Merci d’avoir choisi le Break X1. '
    'Je n’ai pas de code promotionnel confirmé à vous communiquer pour le moment.'
)


class FrenchGrounding(unittest.TestCase):
    setUp = fixture.InboundDrafts.setUp
    tearDown = fixture.InboundDrafts.tearDown
    ready = fixture.InboundDrafts.ready
    ingest = fixture.InboundDrafts.ingest

    def check_saved_reply(self, first_draft):
        latest = f'Bonjour et merci. {CHOICE} {QUESTION}'
        quote = 'On Monday, Support wrote:\nWould you like to compare with the other model?'
        body = escape(latest + '\n\n' + quote).replace('\n', '<br>')
        thread = raw('t1', '<p>' + body + '</p>')
        thread['messages'][0]['internalDate'] = self.thread['messages'][0]['internalDate']
        self.remote.service.users().threads().get().execute.return_value = thread
        state = {**self.state, 'reply_language': 'en'}
        self.ops.update_auto_scan(self.settings.support_email, state['generation'], state)
        self.ingest()
        self.assertEqual(inbound_drafts.dispatch(self.ops, state), 1)
        job, = self.ops.jobs()
        self.assertEqual(job['payload']['reply_language'], 'auto')
        write, reviews = [], []

        async def generate(**request):
            if request['system_instruction'].startswith('You review a human-review-only'):
                reviews.append((request, json.loads(request['user_prompt'])))
                result = {'accepted': False, 'reason': 'The discount is missing or unverified.',
                          'revised_reply': APPROVED_TEXT}
            else:
                write.append(request)
                result = {'status_label': 'AI-Draft-Ready', 'draft_reply': first_draft}
            return LLMGenerationResult(json.dumps(result), 'fixture', 'fixture', [], [])

        provider = SimpleNamespace(provider_name='fixture', supports_images=False, generate_with_tools=generate)
        with (patch.object(main, 'get_agent_runner', side_effect=lambda: AfterSalesAgentRunner(main.get_settings(), provider=provider)),
              patch('app.inquiry_resolution.resolve', AsyncMock(return_value={'models': [], 'resolution_status': 'resolved'})),
              patch('app.customer_erp.prepare', AsyncMock(return_value={'status': 'not_needed', 'orders': []}))):
            self.assertTrue(asyncio.run(main.run_one_job(job['id'])))
        self.assertEqual(len(write), 1)
        self.assertIn('Resolved customer reply language: 法语 (fr).', write[0]['user_prompt'])
        reviewer, evidence = reviews[0]
        self.assertEqual(len(reviews), 1)
        self.assertEqual(reviewer['tools'], [])
        self.assertEqual(evidence['reply_language'], 'fr')
        self.assertEqual(evidence['draft_reply'], first_draft)
        intent = evidence['focus']['customer_intent_evidence']
        self.assertIn(CHOICE, intent['current_choices'])
        self.assertIn(QUESTION, intent['current_requests'])
        self.assertNotIn('Would you like to compare', evidence['focus']['latest_customer_update'])
        saved, = self.gmail.created
        body = saved['reply_body']
        self.assertEqual(check_output(body, 'fr'), 'match')
        self.assertIn(APPROVED_TEXT, body)
        self.assertNotIn('SAVE50', body)
        self.assertNotIn('réduction garantie', body)
        self.assertEqual(review_routes.archive().draft_hint('t1', 'mt1')['body'], body)

    def test_missing_discount_question_is_answered_before_saving(self):
        self.check_saved_reply('Merci d’avoir choisi le Break X1. Nous sommes heureux de vous aider.')

    def test_guaranteed_discount_and_invented_code_are_removed_before_saving(self):
        self.check_saved_reply('Merci d’avoir choisi le Break X1. Vous avez une réduction garantie avec le code SAVE50.')
