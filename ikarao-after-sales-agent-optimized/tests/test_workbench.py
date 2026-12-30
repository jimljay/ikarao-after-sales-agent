"""Human send tests use synthetic data and fake Gmail ONLY; no live sends."""
import asyncio
import base64
import json
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from pathlib import Path
from unittest.mock import MagicMock, patch

from tests import test_api
from app import main
from app.operations import OperationsStore
from app.review_archive import ReviewArchive, review_scores
from app.review_mail import ReviewConflict, read_draft, update_draft, validate_send, list_drafts, search_threads
from app.reply_quality import detect_language, review_quality, customer_text
from app.agent_runner import AfterSalesAgentRunner
from app.llm_providers import LLMGenerationResult

REV='a'*64
THREAD='b'*64


def view():
    return {'id':'r1','thread_id':'t1','revision':REV,'thread_revision':THREAD,'to':'Alex <alex@example.com>',
            'cc':'reviewer@example.com','bcc':'audit@example.com','subject':'Re: Help',
            'body':'Hi Alex, please check the cable.','attachments':[], 'stale':False,
            'turns':[{'sender':'alex@example.com','body':'Order IKA1234 needs help','subject':'Help','date':'today'}]}


class TestWorkbench(unittest.TestCase):
    ready = test_api.TestAPI.ready
    def setUp(self):
        test_api.TestAPI.setUp(self)
        self.ready()
        self.env=patch.dict(os.environ, {'HUMAN_SEND_ENABLED':'true'}, clear=True);self.env.start()
        self.data=view()
        self.gmail.list_review_drafts=MagicMock(return_value={'drafts':[self.data], 'next_page_token':''})
        self.gmail.read_review_draft=MagicMock(side_effect=lambda did:dict(self.data))
        def edit(did, revision, body, options=None):
            if revision!=self.data['revision']:raise ReviewConflict('changed')
            self.data['body']=body;self.data['revision']='c'*64
            if options:self.data.update(managed_footer=options['footer'],editable_body=True,body_version='v2',composer_saved=True)
            return dict(self.data)
        self.gmail.update_review_draft=MagicMock(side_effect=edit)
        self.gmail.prepare_review_send=MagicMock(side_effect=lambda *a:dict(self.data))
        self.gmail.send_review_draft=MagicMock(return_value={'message_id':'sent1','thread_id':'t1'})
        self.gmail.prepare_review_snapshot=MagicMock(side_effect=lambda did,rev,thread,body,opts:
            {'view':{**self.data,'body':body,'managed_footer':opts['footer']},'raw':'synthetic-preview'})
        self.gmail.send_review_snapshot=MagicMock(return_value={'message_id':'sent1','thread_id':'t1'})
        self.gmail.read_review_thread=MagicMock(return_value=self.data)
        self.gmail.read_archived_thread=MagicMock(return_value=self.data)
        self.gmail.search_review_threads=MagicMock(return_value={'threads':[self.data], 'next_page_token':''})
    def tearDown(self):
        self.env.stop();test_api.TestAPI.tearDown(self)
    def prepare(self):
        return self.client.post('/review/drafts/r1/prepare-send',headers=test_api.HEADERS,
            json={'revision':self.data['revision'],'thread_revision':THREAD})
    def test_workbench_requires_auth_for_private_data(self):
        self.assertEqual(self.client.get('/workbench').status_code,200)
        self.assertEqual(self.client.get('/review/drafts').status_code,401)
        self.assertEqual(self.client.get('/review/drafts',headers=test_api.HEADERS).status_code,200)
        self.gmail.send_review_draft.assert_not_called()
    def test_one_time_login_and_cookie_only_work_on_same_origin(self):
        ticket=self.client.post('/review/start-link',headers=test_api.HEADERS).json()['path'].split('=')[1]
        self.assertEqual(self.client.post('/review/connect',headers={'Origin':'https://evil.example'},json={'bootstrap':ticket}).status_code,403)
        self.assertEqual(self.client.post('/review/connect',headers={'Origin':'http://testserver'},json={'bootstrap':ticket}).status_code,200)
        self.assertEqual(self.client.get('/review/drafts').status_code,401)
        self.assertEqual(self.client.post('/review/setup',headers={'Origin':'http://testserver'},json={
            'username':'admin.test','name':'Test Admin','password':'synthetic-password-123'}).status_code,200)
        self.assertEqual(self.client.post('/review/connect',headers={'Origin':'http://testserver'},json={
            'username':'admin.test','password':'synthetic-password-123'}).status_code,200)
        self.assertEqual(self.client.get('/review/drafts').status_code,200)
        # Launch links can never bypass configured username/password accounts.
        self.client.post('/review/disconnect',headers={'Origin':'http://testserver'})
        self.assertTrue(self.client.post('/review/connect',headers={'Origin':'http://testserver'},json={'bootstrap':ticket}).json()['login_required'])
        self.assertEqual(self.client.get('/review/drafts').status_code,401)
        self.assertEqual(self.client.put('/review/drafts/r1',headers={**test_api.HEADERS,'Origin':'https://evil.example'},json={'revision':REV,'body':'New'}).status_code,403)
    def test_edit_persists_before_after_and_history_search(self):
        response=self.client.put('/review/drafts/r1',headers=test_api.HEADERS,json={'revision':REV,'body':'Updated reply'})
        self.assertEqual(response.status_code,200)
        found=self.client.get('/review/history?q=IKA1234',headers=test_api.HEADERS).json()
        self.assertEqual(found['total'],1)
        history=self.client.get('/review/history/t1',headers=test_api.HEADERS).json()
        self.assertEqual(history['events'][0]['data']['after'],'Updated reply')
        self.assertIn('check the cable',history['events'][0]['data']['before'])
        self.gmail.send_review_draft.assert_not_called()
    def test_sending_requires_a_fresh_approval_and_explicit_confirm(self):
        self.assertEqual(self.client.post('/review/drafts/r1/send',headers=test_api.HEADERS,json={'token':'a'*32,'confirmed':True}).status_code,409)
        approval=self.prepare().json()
        self.assertEqual(self.client.post('/review/drafts/r1/send',headers=test_api.HEADERS,json={'token':approval['token'],'confirmed':False}).status_code,422)
        self.gmail.send_review_draft.assert_not_called()
        response=self.client.post('/review/drafts/r1/send',headers=test_api.HEADERS,json={'token':approval['token'],'confirmed':True})
        self.assertEqual(response.json()['status'],'sent')
        self.client.post('/review/drafts/r1/send',headers=test_api.HEADERS,json={'token':approval['token'],'confirmed':True})
        self.gmail.send_review_snapshot.assert_called_once()
        self.assertEqual(self.client.get('/review/history/t1',headers=test_api.HEADERS).json()['events'][0]['action'],'sent')
    def test_changed_thread_blocks_send_and_timeout_is_not_retried(self):
        approval=self.prepare().json()
        self.data['thread_revision']='d'*64
        self.assertEqual(self.client.post('/review/drafts/r1/send',headers=test_api.HEADERS,json={'token':approval['token'],'confirmed':True}).status_code,409)
        self.gmail.send_review_draft.assert_not_called()
        self.data['thread_revision']=THREAD
        approval=self.prepare().json();self.gmail.send_review_snapshot.side_effect=TimeoutError('synthetic only')
        self.assertEqual(self.client.post('/review/drafts/r1/send',headers=test_api.HEADERS,json={'token':approval['token'],'confirmed':True}).status_code,502)
        self.assertEqual(self.prepare().status_code,409)
        self.assertEqual(self.client.post('/review/drafts/r1/send',headers=test_api.HEADERS,json={'token':approval['token'],'confirmed':True}).status_code,409)
        self.gmail.send_review_snapshot.assert_called_once()
    def test_expired_confirmation_and_send_disabled(self):
        with patch('app.operations.time.time',return_value=100):approval=self.prepare().json()
        self.assertEqual(self.client.post('/review/drafts/r1/send',headers=test_api.HEADERS,json={'token':approval['token'],'confirmed':True}).status_code,409)
        with patch.dict(os.environ, {'HUMAN_SEND_ENABLED':'false'}):self.assertEqual(self.prepare().status_code,403)
        self.gmail.send_review_draft.assert_not_called()
    def test_html_has_csp_no_store_and_no_email_html_execution(self):
        response=self.client.get('/workbench')
        self.assertIn("frame-ancestors 'none'",response.headers['content-security-policy'])
        self.assertEqual(response.headers['cache-control'],'no-store')
        self.assertNotIn('__NONCE__',response.text)
        self.assertIn('esc(t.display_body',response.text)
        self.assertIn('esc(t.quoted_body)',response.text)
    def test_mail_search_and_open_does_not_archive_unprocessed_mail(self):
        self.assertEqual(self.client.get('/review/mail?q=older@example.com',headers=test_api.HEADERS).status_code,200)
        self.assertEqual(self.client.get('/review/threads/t1',headers=test_api.HEADERS).status_code,200)
        self.assertEqual(self.client.get('/review/history?q=IKA1234',headers=test_api.HEADERS).json()['total'],0)
        self.client.get('/review/drafts/r1',headers=test_api.HEADERS)
        self.assertEqual(self.client.get('/review/history',headers=test_api.HEADERS).json()['total'],0)
        self.runner.process_ticket.assert_not_called()
    def test_generated_draft_preserves_internal_audit(self):
        self.gmail.contexts['t1'].update(thread_id='t1',turns=[{'role':'customer','body':'Order IKA1234'}])
        self.runner.process_ticket.return_value.update(internal_summary='需要人工核实',evidence=[{'source':'synthetic'}])
        asyncio.run(main.handle_thread('t1'))
        result=self.client.get('/review/history/t1',headers=test_api.HEADERS).json()
        self.assertEqual(result['events'][0]['data']['internal_summary'],'需要人工核实')

    def test_reply_only_edit_preserves_hidden_history_and_audits_full_body(self):
        quote='\n\nOn Tuesday, Alex <alex@example.com> wrote:\n> Old customer message'
        self.data['body']='Old reply'+quote
        response=self.client.get('/review/drafts/r1',headers=test_api.HEADERS)
        self.assertEqual(response.json()['reply_body'],'Old reply\n\nBest regards,\nIkarao Team')
        self.assertEqual(response.json()['quoted_body'],quote)
        response=self.client.put('/review/drafts/r1',headers=test_api.HEADERS,
            json={'revision':REV,'body':'New concise reply','body_mode':'reply'})
        self.assertEqual(response.status_code,200)
        self.assertEqual(self.gmail.update_review_draft.call_args.args[2],'New concise reply'+quote)
        self.assertEqual(response.json()['reply_body'],'New concise reply')
        history=self.client.get('/review/history/t1',headers=test_api.HEADERS).json()
        self.assertEqual(history['events'][0]['data']['after'],'New concise reply'+quote)
        self.gmail.send_review_draft.assert_not_called()

    def test_sources_do_not_claim_all_existing_gmail_drafts_are_ai(self):
        data=self.client.get('/review/drafts',headers=test_api.HEADERS).json()
        self.assertEqual(data['drafts'],[])
        data=self.client.get('/review/drafts?scope=all',headers=test_api.HEADERS).json()
        self.assertEqual(data['drafts'][0]['draft_source'],'gmail')
        store=ReviewArchive(str(Path(self.settings.operations_db_path).parent/'review-history.db'))
        store.event('t1','r1','generated',{'draft_reply':'Synthetic original'})
        data=self.client.get('/review/drafts',headers=test_api.HEADERS).json()
        self.assertEqual(data['drafts'][0]['draft_source'],'agent')

    def test_cached_listing_refresh_and_mutation_invalidates(self):
        self.client.get('/review/drafts',headers=test_api.HEADERS)
        self.client.get('/review/drafts',headers=test_api.HEADERS)
        self.gmail.list_review_drafts.assert_called_once()
        self.client.get('/review/drafts?refresh=true',headers=test_api.HEADERS)
        self.assertEqual(self.gmail.list_review_drafts.call_count,2)
        self.client.put('/review/drafts/r1',headers=test_api.HEADERS,json={'revision':REV,'body':'Updated synthetic'})
        self.client.get('/review/drafts',headers=test_api.HEADERS)
        self.assertEqual(self.gmail.list_review_drafts.call_count,3)

    def test_prepare_bypasses_read_identity_cache(self):
        self.client.get('/review/drafts',headers=test_api.HEADERS)
        self.gmail.get_profile=MagicMock(return_value={'emailAddress':'someoneelse@example.com'})
        self.assertEqual(self.prepare().status_code,502)
        self.gmail.prepare_review_send.assert_not_called()

    def test_rewrite_requires_consent_and_keeps_gmail_draft_untouched(self):
        path='/review/drafts/r1/rewrite'
        self.assertEqual(self.client.post(path,headers=test_api.HEADERS,json={'revision':REV,'confirmed':False}).status_code,422)
        self.runner.process_ticket.assert_not_called()
        self.runner.process_ticket.return_value={**test_api.good_result(),'draft_reply':'Guten Tag, bitte überprüfen Sie das Kabel.'}
        result=self.client.post(path,headers=test_api.HEADERS,json={'revision':REV,'reply_language':'de','confirmed':True})
        self.assertEqual(result.status_code,200)
        self.assertFalse(result.json()['saved'])
        self.assertEqual(self.runner.process_ticket.call_args.args[0]['reply_language'],'de')
        self.gmail.update_review_draft.assert_not_called();self.gmail.send_review_draft.assert_not_called()
        self.assertEqual(self.client.get('/review/history/t1',headers=test_api.HEADERS).json()['events'][0]['action'],'generated_preview')

    def test_rewrite_failure_or_changed_conversation_preserves_old_draft(self):
        path='/review/drafts/r1/rewrite';payload={'revision':REV,'confirmed':True}
        self.assertEqual(self.client.post(path,headers=test_api.HEADERS,json={**payload,'revision':'f'*64}).status_code,409)
        self.runner.process_ticket.assert_not_called()
        self.runner.process_ticket.return_value={'processing_error':True}
        self.assertEqual(self.client.post(path,headers=test_api.HEADERS,json=payload).status_code,502)
        self.runner.process_ticket.return_value={'draft_reply':'Hi Alex, please share your order number so we can check this issue.'}
        self.gmail.read_review_draft.side_effect=[view(),{**view(),'thread_revision':'e'*64}]
        self.assertEqual(self.client.post(path,headers=test_api.HEADERS,json=payload).status_code,409)
        self.gmail.update_review_draft.assert_not_called();self.gmail.send_review_draft.assert_not_called()

    def test_support_scores_stay_with_the_reviewed_draft(self):
        self.data['turns'][-1]['id'] = 'm-t1'
        store = ReviewArchive(str(Path(self.settings.operations_db_path).parent/'review-history.db'))
        current = {'current_emotion': 'E2', 'priority': 4}
        plan = {**current, 'peak_emotion': 'E3', 'next_step': 'private guidance'}
        store.save_generated(self.data, {'support_plan': plan}, 'r1')
        self.assertEqual(store.get_thread('t1')['events'][0]['data']['support_plan'], current)
        def details():
            return self.client.get('/review/drafts/r1', headers=test_api.HEADERS).json()
        self.assertEqual(details()['support_plan'], current)
        self.data['stale'] = True
        self.assertNotIn('support_plan', details())
        self.data['stale'] = False
        self.runner.process_ticket.return_value = {
            'draft_reply': 'Hi Alex, please share your order number so we can check this issue.',
            'support_plan': {**plan, 'current_emotion': 'E1', 'priority': 2}}
        preview = self.client.post('/review/drafts/r1/rewrite', headers=test_api.HEADERS,
                                   json={'revision': REV, 'confirmed': True}).json()
        updated = {'current_emotion': 'E1', 'priority': 2}
        self.assertEqual(preview['support_plan'], updated)
        self.assertNotIn('private guidance', json.dumps(store.get_thread('t1')))
        self.assertEqual(details()['support_plan'], current)
        saved = self.client.put('/review/drafts/r1', headers=test_api.HEADERS,
                                json={'revision': REV, 'body': preview['body']}).json()
        self.assertEqual(saved['support_plan'], updated)
        self.assertNotIn('private guidance', saved['body'])
        self.gmail.send_review_draft.assert_not_called()

    def test_no_reply_header_does_not_carry_old_scores_to_next_message(self):
        store = ReviewArchive(str(Path(self.settings.operations_db_path).parent/'review-history.db'))
        self.data['turns'][-1]['id'] = 'm-first'
        store.save_generated(self.data, {'support_plan': {'current_emotion':'E3','priority':5}}, 'r1')
        self.data['turns'].append({'id':'m-next','sender':'synthetic@example.test','body':'Another question'})
        # Gmail may report stale=False when the draft has no In-Reply-To header.
        self.assertFalse(self.data['stale'])
        result = self.client.get('/review/drafts/r1', headers=test_api.HEADERS)
        self.assertEqual(result.status_code, 200)
        self.assertNotIn('support_plan', result.json())
        saved = self.client.put('/review/drafts/r1', headers=test_api.HEADERS,
                                json={'revision':REV,'body':'A manual reply to the new question.'})
        self.assertEqual(saved.status_code, 200)
        self.assertNotIn('support_plan', saved.json())

    def test_adopt_then_edit_preserves_only_verified_rewrite_scores(self):
        store = ReviewArchive(str(Path(self.settings.operations_db_path).parent/'review-history.db'))
        self.data['turns'][-1]['id'] = 'm-t1'
        store.save_generated(self.data, {'support_plan': {'current_emotion':'E3','priority':5}}, 'r1')
        new = {'current_emotion':'E1','priority':2}
        self.runner.process_ticket.return_value = {'draft_reply':'Hi Alex, please check the speaker input and test again.',
                                                 'support_plan':new,'knowledge_references':[{'id':'not-verbatim'}]}
        preview = self.client.post('/review/drafts/r1/rewrite', headers=test_api.HEADERS,
                                   json={'revision':REV,'confirmed':True}).json()
        payload = {'revision':REV,'body':'Hello Alex, please check the speaker input and test again.',
                   'reviewed_preview_id':preview['reviewed_preview_id']}
        for view in (dict(self.data, thread_revision='e'*64), dict(self.data, turns=[{'id':'other'}])):
            self.assertFalse(store.adopted_preview('r1',REV,payload['body'],'operator',view=view,
                                                   preview_id=payload['reviewed_preview_id']))
        saved = self.client.put('/review/drafts/r1', headers=test_api.HEADERS,json=payload)
        self.assertEqual(saved.status_code,200,saved.text)
        self.assertEqual(saved.json()['support_plan'],new)
        self.assertFalse(saved.json().get('knowledge_references'))
        self.assertEqual(self.client.get('/review/drafts/r1', headers=test_api.HEADERS).json()['support_plan'],new)
        self.gmail.send_review_draft.assert_not_called()

    def test_review_scores_filter_invalid_and_private_values(self):
        for malformed in (None, 'E1', [], {'peak_emotion': 'E3'}, {'priority': True},
                          {'current_emotion': 'E9', 'priority': 0}, {'priority': 6}):
            self.assertEqual(review_scores(malformed), {})
        self.assertEqual(review_scores({'priority': 5, 'current_emotion': 'bad'}),
                         {'support_plan': {'priority': 5}})

    def test_rewrite_separates_internal_notes(self):
        self.runner.process_ticket.return_value={'draft_reply':'[INTERNAL NOTE: internal only]\n\n---\n\nGuten Tag, bitte senden Sie Ihre Bestellnummer.','internal_summary':'人工核查'}
        result=self.client.post('/review/drafts/r1/rewrite',headers=test_api.HEADERS,json={'revision':REV,'reply_language':'de','confirmed':True})
        self.assertEqual(result.status_code,200)
        self.assertNotIn('INTERNAL',result.json()['body'])
        self.assertEqual(result.json()['internal_summary'],'人工核查')



class TestReviewMime(unittest.TestCase):
    def setUp(self):
        self.message=EmailMessage();self.message['To']='alex@example.com';self.message['Cc']='copy@example.com';self.message['Bcc']='blind@example.com'
        self.message['Subject']='Re: Help';self.message['In-Reply-To']='<m1@example.com>'
        self.message.set_content('Before');self.message.add_alternative('<p>Before</p>',subtype='html')
        self.message.add_attachment(b'original attachment bytes',maintype='application',subtype='pdf',filename='invoice.pdf')
        self.g=MagicMock();self.g.support_email='support@ikarao.com'
        self.g._parse_parts.return_value=('Original customer text',[])
        self.raw={'id':'r1','message':{'id':'dm1','threadId':'t1','raw':base64.urlsafe_b64encode(self.message.as_bytes()).decode()}}
        self.drafts=self.g.service.users().drafts();self.drafts.get().execute.side_effect=lambda:self.raw
        self.g.service.users().threads().get().execute.return_value={'messages':[{'id':'m1','labelIds':['INBOX'],'payload':{'headers':[{'name':'Message-ID','value':'<m1@example.com>'}]}}]}
        def update(**kw):self.raw={'id':'r1','message':{'id':'dm2','threadId':'t1','raw':kw['body']['message']['raw']}};return self.raw
        self.drafts.update.side_effect=lambda **kw: MagicMock(execute=lambda:update(**kw))
    def test_body_edit_preserves_recipients_pdf_and_replaces_both_alternatives(self):
        old=read_draft(self.g,'r1');new=update_draft(self.g,'r1',old['revision'],'After <safe>')
        message=BytesParser(policy=policy.default).parsebytes(base64.urlsafe_b64decode(self.raw['message']['raw']))
        self.assertEqual(str(message['Bcc']),'blind@example.com')
        self.assertEqual(next(message.iter_attachments()).get_payload(decode=True),b'original attachment bytes')
        self.assertEqual(message.get_body(('plain',)).get_content().strip(),'After <safe>')
        self.assertIn('&lt;safe&gt;',message.get_body(('html',)).get_content())
        self.assertNotEqual(old['revision'],new['revision'])
        with self.assertRaises(ReviewConflict):update_draft(self.g,'r1',old['revision'],'stale overwrite')
    def test_new_reply_blocks_real_api_send_before_write(self):
        old=read_draft(self.g,'r1')
        self.g.service.users().threads().get().execute.return_value={'messages':[{'id':'m2','payload':{'headers':[{'name':'Message-ID','value':'<m2@example.com>'}]}}]}
        with self.assertRaises(ReviewConflict):validate_send(self.g,'r1',old['revision'],old['thread_revision'])
        self.drafts.send.assert_not_called()


class TestArchiveAndConcurrency(unittest.TestCase):
    def test_archive_survives_reopen_and_searches_body_safely(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=str(Path(tmp)/'archive.db');store=ReviewArchive(path);store.save_thread(view())
            self.assertEqual(store.search()['total'],0)
            store.event('t1','r1','edited',{'after':'Synthetic reply'})
            reopened=ReviewArchive(path)
            self.assertEqual(reopened.search('IKA1234')['total'],1)
            self.assertEqual(reopened.search("%' OR 1=1 --")['total'],0)
            self.assertEqual(reopened.get_thread('t1')['turns'][0]['body'],'Order IKA1234 needs help')
    def test_parallel_human_clicks_claim_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            a=OperationsStore('sqlite',str(Path(tmp)/'ops.db'));b=OperationsStore('sqlite',str(Path(tmp)/'ops.db'))
            approval=a.prepare_human_send('support@ikarao.com','r1',REV,THREAD)
            with ThreadPoolExecutor(max_workers=2) as pool:
                claimed=list(pool.map(lambda store:store.claim_human_send('support@ikarao.com','r1',approval['token']),[a,b]))
            self.assertEqual(sum(v is not None for v in claimed),1);a.close();b.close()


class TestReplyLanguageAndBatch(unittest.TestCase):
    GERMAN='Hallo, ich habe drei Fragen zur Shell S1. Ist die Installation einer externen APK möglich? Kann die App auf meine USB-Festplatte zugreifen? Werden die beiden Mikrofone erkannt? Danke.'
    def test_customer_language_ignores_support_signature_and_short_followup(self):
        turns=[{'role':'customer','body':self.GERMAN},{'role':'support','body':'Thanks for your order. Please check the cable.'},{'role':'customer','body':'OK'}]
        self.assertEqual(detect_language(customer_text(turns)),'de')
        self.assertEqual(detect_language('OK'),'')
        warnings=review_quality({'turns':turns,'body':'技术\nBest Regards\nIkarao Team\nQuick start\nhttps://example.com'})['quality_warnings']
        self.assertTrue(any('过短' in w for w in warnings))
        self.assertTrue(any('中文' in w for w in warnings))
        warnings=review_quality({'turns':turns,'body':'Hello, thank you for your question. Please share your order number so that we can check the issue with your product.'})['quality_warnings']
        self.assertTrue(any('德语' in w and '英语' in w for w in warnings))

    def test_prompt_uses_customer_context_and_explicit_language(self):
        from unittest.mock import AsyncMock
        from dataclasses import replace
        with patch.dict(os.environ,{},clear=True):settings=main.Settings.from_env()
        provider=MagicMock();provider.provider_name='fake'
        draft = LLMGenerationResult(json.dumps({
            'status_label':'AI-Draft-Ready',
            'draft_reply':'Guten Tag, wir prüfen die drei Fragen zur Shell S1.',
        }), 'fake','fake',[],[])
        verdict = LLMGenerationResult('{"accepted": true, "reason": "Grounded."}', 'fake','fake',[],[])
        provider.generate_with_tools=AsyncMock(side_effect=[draft, verdict])
        runner=AfterSalesAgentRunner(replace(settings,lingxing_mcp_url=''),provider=provider)
        result = asyncio.run(runner.process_ticket({'turns':[{'role':'customer','body':self.GERMAN},{'role':'support','body':'Thanks.'}],'reply_language':'de'}))
        generation, review = provider.generate_with_tools.call_args_list
        args = generation.kwargs
        self.assertIn('Operator chose 德语 (de)',args['user_prompt'])
        self.assertIn('answer each one',args['system_instruction'])
        self.assertIn(self.GERMAN,args['user_prompt'])
        self.assertEqual(json.loads(review.kwargs['user_prompt'])['reply_language'], 'de')
        self.assertEqual(result['reply_focus_review']['status'], 'accepted')

    def test_metadata_listing_batches_preserve_order_and_skip_deleted(self):
        client=MagicMock();client.label_map={'AI-Draft-Ready':'AI-Draft-Ready'}
        service=client.service;draft_api=service.users().drafts()
        draft_api.list().execute.return_value={'drafts':[{'id':'r1','message':{'id':'m1'}},{'id':'r2','message':{'id':'m2'}}],'nextPageToken':'next'}
        service.users().labels().list().execute.return_value={'labels':[]}
        callbacks=[]
        def make_batch(callback):
            batch=MagicMock();callbacks.append(batch)
            def execute():
                # Out-of-order server responses must not reorder the UI.
                callback('r2',{'id':'m2','threadId':'t2','payload':{'headers':[{'name':'Subject','value':'Two'}]}},None)
                callback('r1',{'id':'m1','threadId':'t1','payload':{'headers':[{'name':'Subject','value':'One'}]}},None)
            batch.execute.side_effect=execute;return batch
        service.new_batch_http_request.side_effect=make_batch
        result=list_drafts(client)
        self.assertEqual([d['subject'] for d in result['drafts']],['One','Two'])
        self.assertEqual(result['next_page_token'],'next')
        self.assertEqual(callbacks[0].add.call_count,2);callbacks[0].execute.assert_called_once()
        service.users().messages().get().execute.assert_not_called()

    def test_batch_failure_is_visible_and_mail_search_is_batched(self):
        client=MagicMock();client.label_map={}
        service=client.service
        service.users().drafts().list().execute.return_value={'drafts':[{'id':'r1','message':{'id':'m1'}}]}
        service.users().labels().list().execute.return_value={'labels':[]}
        def make_batch(callback):
            batch=MagicMock();batch.execute.side_effect=lambda:callback('r1',None,TimeoutError('synthetic failure'));return batch
        service.new_batch_http_request.side_effect=make_batch
        with self.assertRaises(TimeoutError):list_drafts(client)
        service.users().threads().list().execute.return_value={'threads':[{'id':'t1'}]}
        def mail_batch(callback):
            batch=MagicMock();batch.execute.side_effect=lambda:callback('t1',{'id':'t1','messages':[{'id':'m1','payload':{'headers':[{'name':'Subject','value':'Hello'}]}}]},None);return batch
        service.new_batch_http_request.side_effect=mail_batch
        self.assertEqual(search_threads(client)['threads'][0]['subject'],'Hello')
        service.users().threads().get().execute.assert_not_called()
