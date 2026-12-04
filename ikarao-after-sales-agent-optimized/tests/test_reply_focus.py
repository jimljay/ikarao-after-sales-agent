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


if __name__=='__main__':unittest.main()
