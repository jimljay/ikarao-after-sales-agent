"""Language regression independent of Chinese workbench chrome; no live mail writes."""
import asyncio,json,re,unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock,MagicMock,patch
import test_api,test_workbench
from app import main,review_routes
from app.agent_runner import AfterSalesAgentRunner
from app.llm_providers import LLMGenerationResult

EN='Thank you for explaining the audio issue. Please describe when the sound cuts out.'
ZH='谢谢您说明声音中断的情况。请问是所有音源都会中断，还是只有某个输入会这样？'
class IndependentReplyLanguage(unittest.TestCase):
    setUp=test_workbench.TestWorkbench.setUp
    ready=test_api.TestAPI.ready
    tearDown=test_workbench.TestWorkbench.tearDown

    def context(self,readings=None):
        return {'thread_id':'t1','sender':'alex@example.com','sender_email':'alex@example.com','subject':'Sound problem',
                'ui_language':'zh','reply_language':'en','attachments':[],
                'turns':[{'id':'m-t1','role':'customer','sender':'alex@example.com',
                          'body':'Hello, the microphone loses sound during playback. I attached a recording. Could you help?'}],
                'attachment_readings':readings or []}

    def run_agent(self,choice='en',readings=None,timeout=False):
        calls=[]
        async def generate(**kw):
            calls.append(kw)
            if timeout:raise TimeoutError('synthetic model timeout')
            # A tool-free attachment reviewer returns an explicit verdict.
            result={'accepted':True} if not kw['tools'] else {'draft_reply':ZH if choice=='zh' else EN,'status_label':'AI-Draft-Ready'}
            return LLMGenerationResult(json.dumps(result),'mock','mock',[],[])
        provider=SimpleNamespace(provider_name='mock',supports_images=False,generate_with_tools=generate)
        ctx={**self.context(readings),'reply_language':choice}
        with patch('app.inquiry_resolution.resolve',AsyncMock(return_value={'models':[],'status':'unknown','resolution_status':'resolved'})),patch('app.customer_erp.prepare',AsyncMock(return_value={'status':'not_needed','orders':[]})):
            result=asyncio.run(AfterSalesAgentRunner(main.get_settings(),provider=provider).process_ticket(ctx))
        return result,calls

    def test_chinese_ui_english_customer_normal_draft_remains_english(self):
        r,calls=self.run_agent();self.assertEqual(r['draft_reply'],EN)
        self.assertNotRegex(r['draft_reply'],r'[一-鿿]');self.assertIn('Operator chose 英语 (en)',calls[0]['user_prompt'])

    def test_unsupported_video_and_model_timeout_acknowledgements_stay_english(self):
        files=[{'filename':'video.mov','status':'unsupported','message_id':'m-t1'}]
        for timeout in (False,True):
            with self.subTest(timeout=timeout):
                r,_=self.run_agent(readings=files,timeout=timeout)
                self.assertFalse(r['processing_error']);self.assertTrue(r['draft_reply']);self.assertNotRegex(r['draft_reply'],r'[一-鿿]')
                self.assertNotIn('watched',r['draft_reply'].lower())

    def test_explicit_chinese_choice_survives_attachment_timeout(self):
        r,_=self.run_agent(choice='zh',readings=[{'filename':'only.mov','status':'unsupported'}],timeout=True)
        self.assertFalse(r['processing_error']);self.assertRegex(r['draft_reply'],r'[一-鿿]')

    def test_rewrite_honours_each_explicit_choice_without_saving_the_manual_draft(self):
        ctx=self.context();ctx.update(skip=False,latest_message_id='m-t1',rfc_message_id='<m@example.test>')
        self.gmail.contexts['t1']=ctx
        original=self.data['body']
        for choice,body in [('en',EN),('zh',ZH)]:
            self.runner.process_ticket.return_value={'draft_reply':body,'processing_error':False,'status_label':'AI-Draft-Ready'}
            response=self.client.post('/review/drafts/r1/rewrite',headers=test_api.HEADERS,json={'revision':self.data['revision'],'reply_language':choice,'confirmed':True})
            self.assertEqual(response.status_code,200,response.text)
            expected = ('Hello,\n\nThank you for explaining the audio issue.\n\nPlease describe when the sound cuts out.'
                        if choice == 'en' else '您好！\n\n谢谢您说明声音中断的情况。\n\n请问是所有音源都会中断，还是只有某个输入会这样？')
            self.assertEqual(response.json()['editor_body'],expected)
            self.assertEqual(response.json()['body'],expected+'\n\nBest regards,\nIkarao Team')
            self.assertEqual(self.runner.process_ticket.call_args.args[0]['reply_language'],choice)
            self.assertEqual(self.data['body'],original);self.gmail.update_review_draft.assert_not_called();self.gmail.send_review_draft.assert_not_called()

    def test_wrong_language_model_output_does_not_replace_an_english_manual_reply(self):
        ctx=self.context();ctx.update(skip=False,latest_message_id='m-t1',rfc_message_id='<m@example.test>');self.gmail.contexts['t1']=ctx
        original=self.data['body'];self.runner.process_ticket.return_value={'draft_reply':ZH,'processing_error':False,'status_label':'AI-Draft-Ready'}
        r=self.client.post('/review/drafts/r1/rewrite',headers=test_api.HEADERS,json={'revision':self.data['revision'],'reply_language':'en','confirmed':True})
        self.assertEqual(r.status_code,502);self.assertEqual(self.data['body'],original);self.gmail.update_review_draft.assert_not_called()

    def test_existing_chinese_staff_draft_is_preserved_and_warned_for_english_customer(self):
        view={**self.context(),'latest_rfc_id':'<m@example.test>','thread_revision':self.data['thread_revision']}
        saved={**self.data,'body':ZH,'turns':view['turns']}
        self.gmail.find_workbench_draft=MagicMock(return_value=saved)
        with patch('app.mail_sync.store',return_value=SimpleNamespace(get=lambda _:view)),patch.object(review_routes,'start_selected_job') as start:
            r=self.client.post('/review/threads/t1/prepare-reply',headers=test_api.HEADERS,json={'confirmed':True})
        self.assertEqual(r.status_code,200,r.text);draft=r.json()['draft']
        self.assertEqual(draft['body'],ZH);self.assertTrue(draft['quality_warnings'])
        start.assert_not_called();self.gmail.update_review_draft.assert_not_called();self.gmail.send_review_draft.assert_not_called()

    def test_english_body_with_chinese_closing_is_repaired_as_a_whole(self):
        calls=[]
        async def generate(**kw):
            calls.append(kw)
            body=EN+'\n\n祝好，\nIkarao Support' if len(calls)==1 else EN+'\n\nBest regards,\nIkarao Support'
            return LLMGenerationResult(json.dumps({'draft_reply':body,'status_label':'AI-Draft-Ready'}),'mock','mock',[],[])
        p=SimpleNamespace(provider_name='mock',supports_images=False,generate_with_tools=generate)
        with patch('app.inquiry_resolution.resolve',AsyncMock(return_value={'models':[],'status':'unknown','resolution_status':'resolved'})),patch('app.customer_erp.prepare',AsyncMock(return_value={'status':'not_needed','orders':[]})):
            result=asyncio.run(AfterSalesAgentRunner(main.get_settings(),provider=p).process_ticket(self.context()))
        self.assertNotRegex(result['draft_reply'],r'[一-鿿]');self.assertFalse(result['processing_error'])
        self.assertEqual(result['language_repair'],'translated');self.assertEqual(len(calls),2);self.assertEqual(calls[-1]['tools'],[])

    def test_saved_batch_english_choice_does_not_need_new_metadata_to_remain_valid(self):
        from app.reply_quality import batch_reply_choice
        self.assertEqual(batch_reply_choice({'reply_language':'en'}),'en')
        self.assertEqual(batch_reply_choice({'reply_language':'auto'}),'auto')
