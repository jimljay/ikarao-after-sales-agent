import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock,patch

import test_api
from app import main
from app.agent_runner import AfterSalesAgentRunner
from app.llm_providers import LLMGenerationResult
from app.quick_reply import first_reply
from app.reply_quality import target_language,draft_readiness_error
from app.workbench_features import FeatureStore


MESSAGE='My screen shows 无法连接到设备. How can I change the language to English?'
def turn(body,role='customer',sender='buyer@example.test'):
    return {'id':'last','sender':sender,'role':role,'body':body}


class ReplyTargets(unittest.TestCase):
    def test_english_surrounding_a_quoted_device_error_wins_over_han_count(self):
        for text in (MESSAGE,'Reset 音?', 'Thanks!\n-- \n客服团队'):
            self.assertEqual(first_reply({'turns':[turn(text)]})['language'],'en')
        self.assertEqual(first_reply({'turns':[turn(MESSAGE)]},'zh')['language'],'zh')
    def test_short_current_turn_uses_same_customer_only(self):
        history=[turn('Bonjour, pourriez-vous vérifier mon appareil avec votre équipe ?'),turn('请您核对售后处理资料。','support'),turn('OK')]
        self.assertEqual(target_language(history),'fr')
        history[-1]['sender']='unrelated@example.test'
        self.assertEqual(target_language(history),'en')
    def test_short_but_complete_chinese_reply_passes_signature_only_does_not(self):
        self.assertFalse(draft_readiness_error('谢谢您说明声音中断的情况。请问是所有音源都会中断，还是只有某个输入会这样？','zh'))
        self.assertTrue(draft_readiness_error('客服团队','zh'))
    def test_saved_batch_language_and_legacy_default(self):
        from app.reply_quality import batch_reply_choice
        self.assertEqual(batch_reply_choice({}),'auto')
        self.assertEqual(batch_reply_choice({'reply_language':'en'}),'en')
        self.assertEqual(batch_reply_choice({'reply_language':'auto'}),'auto')
        self.assertEqual(batch_reply_choice({'reply_language':'en','reply_language_explicit':True}),'en')
        self.assertEqual(batch_reply_choice({'reply_language':'de'}),'de')

    def test_job_retry_in_other_language_is_not_reused(self):
        with tempfile.TemporaryDirectory() as t:
            s=FeatureStore(Path(t)/'features.db','support@example.com')
            en=s.new_job('d',1,'agent',reply_language='en')[0]
            self.assertFalse(s.new_job('d',1,'agent',reply_language='en')[1])
            zh=s.new_job('d',1,'agent',reply_language='zh')[0]
            self.assertNotEqual(en['id'],zh['id'])


class DraftLanguageRepair(unittest.TestCase):
    setUp=test_api.TestAPI.setUp
    tearDown=test_api.TestAPI.tearDown

    def process(self,fixed):
        vals=iter(['您好，我们收到您关于设备连接问题的描述。请告诉我们您看到的提示。',fixed])
        async def generate(**kw):
            return LLMGenerationResult(json.dumps({'draft_reply':next(vals),'status_label':'AI-Draft-Ready'}),'fake','fake',[],[])
        provider=SimpleNamespace(provider_name='fake',supports_images=False,generate_with_tools=generate)
        ctx={'thread_id':'t','turns':[turn(MESSAGE)],'reply_language':'auto','ui_language':'zh'}
        with patch('app.customer_erp.prepare',AsyncMock(return_value={'status':'not_needed','orders':[]})):
            return asyncio.run(AfterSalesAgentRunner(main.get_settings(),provider=provider).process_ticket(ctx))
    def test_wrong_language_is_repaired_without_internal_notes(self):
        r=self.process('Thanks for describing the connection message. Which model are you using?')
        self.assertEqual(r['language_repair'],'translated')
        self.assertEqual(r['target_reply_language'],'en')
        self.assertNotRegex(r['draft_reply'],'[一-鿿]')
    def test_failed_language_repair_leaves_a_clean_editable_body(self):
        r=self.process('这是不正确的语言。')
        self.assertEqual(r['language_repair'],'fallback')
        self.assertTrue(r['processing_error'])
        self.assertEqual(r['draft_reply'],'')
