"""Semantic follow-up review; synthetic provider only, never a real send."""
import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock,patch

import test_api
from app import main
from app.agent_runner import AfterSalesAgentRunner
from app.llm_providers import LLMGenerationResult
from app.reply_focus import context
from app.structured_kb import KB_AUTHORITY, retrieve_kb


def thread():
    return {'thread_id':'t1','sender':'customer@example.com','sender_email':'customer@example.com','subject':'Microphone effect button',
            'latest_message_id':'m-t1','rfc_message_id':'<t1@example.com>','attachments':[],'order_id_hints':[],
            'turns':[{'role':'customer','sender':'customer@example.com','body':'Can voice effects be disabled permanently? The button is accidentally pressed while singing.'},
                     {'role':'support','body':'How are you holding the microphone? Is your thumb near the effect button when you sing?'},
                     {'role':'customer','sender':'customer@example.com','body':'When we bring out karaoke alcohol is usually involved, haha. People tend to have their thumb near the button while singing and press it accidentally.'}]}


def generated(data):return LLMGenerationResult(json.dumps(data),'fake','fake',[],[])


class ReplyFocus(unittest.TestCase):
    ready=test_api.TestAPI.ready
    setUp=test_api.TestAPI.setUp
    tearDown=test_api.TestAPI.tearDown
    def build_runner(self,verdict):
        calls=[]
        async def generate(**kw):
            calls.append(kw)
            if len(calls)==1:return generated({'status_label':'AI-Draft-Ready','draft_reply':'Sounds like a fun party! Please explain how you hold the mic. We forwarded this to R&D; the effect button cannot be disabled.'})
            return generated(verdict)
        provider=SimpleNamespace(provider_name='fake',supports_images=False,generate_with_tools=generate)
        return AfterSalesAgentRunner(self.settings,provider=provider),calls
    def process(self,verdict):
        runner,calls=self.build_runner(verdict)
        with patch('app.customer_erp.prepare',AsyncMock(return_value={'status':'not_needed','orders':[]})):
            result=asyncio.run(runner.process_ticket(thread()))
        return result,calls
    def test_followup_review_replies_to_thumb_mispress_and_removes_old_question_and_invented_capability(self):
        expected="Thank you—that explains it. Your thumb naturally rests near the effects button while singing, so it can be pressed without noticing. You'd like a way to avoid that accidental change."
        result,calls=self.process({'accepted':False,'reason':'The latest update already answers the grip question; no capability/action evidence exists.','revised_reply':expected})
        self.assertEqual(result['draft_reply'],expected);self.assertFalse(result['processing_error'])
        self.assertEqual(result['reply_focus_review']['status'],'revised');self.assertEqual(len(calls),2)
        self.assertEqual(calls[1]['tools'],[])
        review=json.loads(calls[1]['user_prompt']);self.assertIn('thumb',review['focus']['latest_customer_update'])
        self.assertIn('not verified',review['focus']['instruction'])
    def test_valid_review_keeps_grounded_body(self):
        runner,calls=self.build_runner({'accepted':True,'reason':'Grounded.'})
        original='Thank you for clarifying where your thumb rests. The concern is avoiding accidental effect changes during singing.'
        async def generate(**kw):
            calls.append(kw)
            return generated({'status_label':'AI-Draft-Ready','draft_reply':original} if len(calls)==1 else {'accepted':True,'reason':'Directly addresses the current update.'})
        runner.provider.generate_with_tools=generate
        with patch('app.customer_erp.prepare',AsyncMock(return_value={'status':'not_needed','orders':[]})):result=asyncio.run(runner.process_ticket(thread()))
        self.assertEqual(result['draft_reply'],original);self.assertEqual(result['reply_focus_review']['status'],'accepted')
    def test_semantic_failure_blocks_preparation_in_actual_entry_without_writing_draft(self):
        self.ready();runner,_=self.build_runner({'reason':'Malformed assessment'})
        self.gmail.contexts['t1']=thread()
        with patch.object(main,'_agent_runner',runner),patch('app.customer_erp.prepare',AsyncMock(return_value={'status':'not_needed','orders':[]})):
            with self.assertRaisesRegex(RuntimeError,'model_generation_failed'):asyncio.run(main.handle_thread('t1'))
        self.assertEqual(self.gmail.created,[])
    def test_unsupported_review_revision_still_hits_human_decision_guard(self):
        result,_=self.process({'accepted':False,'reason':'Revise','revised_reply':'We will send you a free replacement.'})
        self.assertTrue(result['human_decision_guarded']);self.assertNotIn('We will send',result['draft_reply'])
    def test_focus_is_structural_not_a_button_or_alcohol_keyword_filter(self):
        focus=context([{'role':'support','body':'Which step fails when using the application?'},
                       {'role':'customer','body':'The account sign-in step now works, but the next screen stays blank after loading.'}])
        self.assertTrue(focus['review_needed']);self.assertIn('next screen',focus['latest_customer_update'])
        self.assertNotIn('button',focus['latest_customer_update'])
    def test_latest_unquoted_reply_is_target(self):
        value=thread();value['turns'][-1]['body']+='\n\nOn Tuesday, Support wrote:\nOld unrelated request?'
        focus=context(value['turns']);self.assertNotIn('Old unrelated',focus['latest_customer_update'])

    def test_karafun_review_and_drafting_share_ready_evidence_and_safe_audit(self):
        ticket = thread()
        ticket['subject'] = 'Quick question'
        question = 'How do I claim my free six months of KaraFun membership?'
        ticket['turns'] = [{'role':'support', 'body':'What would you like help with?'},
                           {'role':'customer', 'body':question + '\n> PRIVATE_TOKEN customer@example.com'}]
        url = 'https://drive.google.com/file/d/1peCeFf6bh6VTWd9U6WXpEtLIVmnIfV0p/view'
        draft = ('If the offer applies, use an email never registered with KaraFun and a device SN '
                 'that has never redeemed the offer. Avoid * in your password. Follow this tutorial: ' + url)
        calls = []

        async def generate(**kwargs):
            calls.append(kwargs)
            if kwargs['tools']:
                return generated({'status_label':'AI-Draft-Ready', 'draft_reply':draft})
            evidence = json.loads(kwargs['user_prompt'])['structured_kb']['matches'][0]
            return generated({'accepted': '星号 *' in evidence['snippet'] and url in evidence['public_urls']})

        provider = SimpleNamespace(provider_name='fake', supports_images=False, generate_with_tools=generate)
        result = asyncio.run(AfterSalesAgentRunner(self.settings, provider=provider).process_ticket(ticket))
        write, review = calls
        self.assertEqual(review['tools'], [])
        self.assertIn(KB_AUTHORITY, write['system_instruction'])
        self.assertIn(KB_AUTHORITY, review['system_instruction'])
        section = write['user_prompt'].split('Structured after-sales KB references', 1)[1].split('\n', 2)[1]
        kb = json.loads(section)
        self.assertEqual(json.loads(review['user_prompt'])['structured_kb'], kb)
        self.assertNotRegex(section, r'"path"|"source_ref"|\.md\b')
        self.assertEqual(result['reply_focus_review']['status'], 'accepted')
        self.assertEqual(result['draft_reply'], draft)
        self.assertFalse(result['processing_error'])
        audit = result['structured_kb_audit']
        self.assertEqual(set(audit), {'status', 'index_digest', 'ready_count', 'query_source', 'model_used', 'matched_cards'})
        self.assertEqual(audit['query_source'], 'body')
        self.assertEqual(audit['index_digest'], kb['index_digest'])
        self.assertEqual(audit['matched_cards'], [
            {k: card[k] for k in ('id', 'domain', 'matched_heading', 'score')} for card in kb['matches']])
        self.assertNotRegex(json.dumps(audit), 'PRIVATE_TOKEN|customer@example|How do I|https://')

    def test_kb_failures_leave_a_reviewable_ticket_without_partial_evidence(self):
        for target in ('app.agent_runner.build_kb_query', 'app.structured_kb.retrieve_kb',
                       'app.agent_runner.prompt_payload', 'app.agent_runner.audit_summary'):
            with self.subTest(target=target), patch(target, side_effect=RuntimeError('private@example.test')) as fail:
                with self.assertLogs('ikarao.agent_runner', level='WARNING') as logs:
                    result, calls = self.process({'accepted':True})
                fail.assert_called_once()
                self.assertNotIn('private@example.test', str(logs.output))
                self.assertFalse(result['processing_error'])
                self.assertTrue(result['draft_reply'])
                write, review = calls
                section = write['user_prompt'].split('Structured after-sales KB references', 1)[1].split('\n', 2)[1]
                unavailable = {'status':'unavailable', 'matches':[]}
                self.assertEqual(json.loads(section), unavailable)
                self.assertEqual(json.loads(review['user_prompt'])['structured_kb'], unavailable)
                audit = result['structured_kb_audit']
                self.assertEqual(audit['status'], 'unavailable')
                self.assertEqual(audit['matched_cards'], [])
                self.assertNotIn('private@example.test', json.dumps(audit))

    def test_failed_erp_kb_retry_drops_unscoped_hits(self):
        order = {'id':'order', 'order_number':'IKA1234', 'items':[
            {'product_mapping':{'status':'matched', 'model':'Break X2 WBT100'}}]}
        initial = retrieve_kb('KaraFun membership')
        self.assertTrue(initial['matches'])
        with (patch('app.agent_runner._cached_order_evidence', return_value={'status':'ready', 'orders':[order]}),
              patch('app.inquiry_resolution.resolve', AsyncMock(return_value={
                  'models':[], 'resolution_status':'resolved'})),
              patch('app.customer_inquiry.product_summary', return_value=({'order_number':'IKA1234'}, [], {})),
              patch('app.structured_kb.retrieve_kb', side_effect=[initial, RuntimeError()]) as search,
              self.assertLogs('ikarao.agent_runner', level='WARNING')):
            result, calls = self.process({'accepted':True})
        self.assertEqual([c.kwargs['model'] for c in search.call_args_list], [None, 'Break X2 WBT100'])
        self.assertFalse(result['processing_error'])
        self.assertEqual(result['structured_kb_audit']['status'], 'unavailable')
        self.assertEqual(json.loads(calls[1]['user_prompt'])['structured_kb'], {'status':'unavailable', 'matches':[]})
        self.assertNotIn(initial['matches'][0]['id'], calls[0]['user_prompt'])

    def test_only_scoped_erp_model_triggers_retrieval_again(self):
        ticket = thread()
        question = 'How long does battery last?'
        ticket.update(subject='Question', turns=[{'role':'customer', 'sender':ticket['sender'], 'body':question}])
        model = 'Break X2 WBT100'
        order = {'id':'order', 'order_number':'IKA1234', 'items':[
            {'product_mapping':{'status':'matched', 'model':model}}]}
        for scope, expected in (({}, [None]), ({'order_number':'IKA1234'}, [None, model])):
            with self.subTest(scope=scope):
                runner, calls = self.build_runner({'accepted':True})
                with (patch('app.agent_runner._cached_order_evidence', return_value={'status':'ready', 'orders':[order]}),
                      patch('app.inquiry_resolution.resolve', AsyncMock(return_value={
                          'models':[], 'resolution_status':'resolved'})),
                      patch('app.customer_inquiry.product_summary', return_value=(scope, [], {})),
                      patch('app.structured_kb.retrieve_kb', wraps=retrieve_kb) as search):
                    result = asyncio.run(runner.process_ticket(ticket))
                self.assertEqual([c.kwargs['model'] for c in search.call_args_list], expected)
                self.assertTrue(all(c.args == (question,) for c in search.call_args_list))
                self.assertEqual(result['structured_kb_audit']['model_used'], expected[-1])
                section = calls[0]['user_prompt'].split('Structured after-sales KB references', 1)[1].split('\n', 2)[1]
                self.assertEqual(json.loads(section)['matches'][0]['id'], 'products-break-x2')
                self.assertEqual(json.loads(section)['matches'][0]['score'],
                                 retrieve_kb(question, model=expected[-1])['matches'][0]['score'])

    def test_unrelated_purchase_cannot_select_a_model_or_break_a_comparison(self):
        ticket = thread()
        ticket.update(subject='Quick question', turns=[{
            'role':'customer', 'sender':ticket['sender'], 'body':'What are the battery specs?'}])
        history = {'purchases':[{'product':'Shell S3', 'locked_fields':['product']}]}
        for models, expected in (([], None), (['Break X1'], 'Break X1'), (['Break X1', 'Break X2'], None)):
            with self.subTest(models=models):
                runner, _ = self.build_runner({'accepted':True})
                with (patch('app.agent_runner._cached_order_evidence', return_value={'status':'ready', 'orders':[]}),
                      patch('app.customer_profiles.store', return_value=SimpleNamespace(customer=lambda _: history)),
                      patch('app.inquiry_resolution.resolve', AsyncMock(return_value={'models':models})),
                      patch('app.structured_kb.retrieve_kb', wraps=retrieve_kb) as search):
                    result = asyncio.run(runner.process_ticket(ticket))
                self.assertEqual(search.call_count, 1)
                self.assertEqual(search.call_args.kwargs['model'], expected)
                self.assertEqual(result['structured_kb_audit']['model_used'], expected)

    def test_kb_tool_hides_local_sop_paths_from_provider(self):
        runner, _ = self.build_runner({'accepted':True})
        result = asyncio.run(runner._execute_tool('search_after_sales_kb', {'topic':'KaraFun'}))
        self.assertIn('Local SOP', [row['source'] for row in result['matches']])
        self.assertTrue(result['matches'][0]['public_urls'])
        self.assertNotRegex(json.dumps(result), r'"path"|"source_ref"|\.md\b|\.\./')
        self.assertLessEqual(len(json.dumps(result)), 8000)


if __name__=='__main__':unittest.main()
