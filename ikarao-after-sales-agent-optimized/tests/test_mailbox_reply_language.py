"""Real reply routes with two isolated Gmail doubles and a local model double."""
import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import test_api
import test_mailboxes_backend as fixtures
from app import mailboxes, main, review_routes
from app.agent_runner import AfterSalesAgentRunner
from app.llm_providers import LLMGenerationResult
from app.reply_language import check_output

DUTCH = 'Beste, sinds de nieuwe internetverbinding krijg ik geen liedjes meer. Kunt u mij helpen?'
QUOTE = 'On Monday, Support wrote:\nPlease check your internet connection and enter the code again.'
REPLIES = {'ru':'Спасибо за уточнение. Подскажите, пожалуйста, когда именно пропадают песни?', 'nl':'Bedankt voor uw bericht. Wat ziet u op het scherm als u een liedje kiest?',
           'fr':'Merci pour votre message. Vous avez choisi le Break X1. Nous allons vérifier si un code promotionnel est disponible et si la livraison est possible avant vendredi.',
           'en':'Thank you for your message. What appears on the screen when you select a song?'}


class ReplyLanguage(unittest.TestCase):
    setUp = fixtures.Mailboxes.setUp
    tearDown = fixtures.Mailboxes.tearDown
    ready = fixtures.Mailboxes.ready
    add = fixtures.Mailboxes.add
    start = fixtures.Mailboxes.start
    login = fixtures.Mailboxes.login
    h = fixtures.Mailboxes.h

    def test_selection_worker_rewrite_and_saved_body_in_both_mailboxes(self):
        self.check_selection_and_rewrite(DUTCH, 'nl')

    def test_russian_selection_worker_rewrite_and_saved_body_in_both_mailboxes(self):
        self.check_selection_and_rewrite('В приложении иногда пропадают песни. Перезагрузка не помогла.', 'ru')

    def test_french_selection_worker_rewrite_and_saved_body_in_both_mailboxes(self):
        self.check_selection_and_rewrite('Hello, je souhaite choisir le Break X1. Auriez-vous un code promo ? '
                                         'Pouvez-vous aussi vérifier la livraison avant vendredi ?', 'fr',
                                         ('code promo', 'livraison avant vendredi'))

    def check_selection_and_rewrite(self, inbound, expected, requests=()):
        self.add()
        clients = {}
        view = {**self.data, 'id':'draft-1', 'latest_rfc_id':'<t1@example.com>', 'latest_customer_message_id':'m-t1',
                'turns':[dict(id='m-t1',role='customer',sender='alex@example.com',body=inbound+'\n'+QUOTE)]}
        boxes = mailboxes.all_boxes()
        for box in boxes:
            email = box['email']
            mailboxes.operations(box).configure_auto_scan(email, False, 60, 3, True, 'en')
            client = test_api.FakeGmail()
            client.get_profile = MagicMock(return_value={'emailAddress': email})
            client.contexts['t1'] = {**test_api.context('t1'), 'turns':view['turns'], 'sender_email':'alex@example.com'}
            client.read_review_thread = MagicMock(return_value=view)
            client.read_review_draft = MagicMock(return_value={**view,'composer_saved':True})
            client.find_workbench_draft = MagicMock(return_value=None)
            clients[email] = client

        prompts = []
        async def generate(**kwargs):
            prompt = kwargs['user_prompt']
            if kwargs['system_instruction'].startswith('You review a human-review-only'):
                return LLMGenerationResult(json.dumps({'accepted': True}), 'mock', 'mock', [], [])
            prompts.append(prompt)
            lang = expected if f'({expected})' in prompt else 'en'
            result = dict(draft_reply=REPLIES[lang], status_label='AI-Draft-Ready')
            return LLMGenerationResult(json.dumps(result), 'mock', 'mock', [], [])
        provider = SimpleNamespace(provider_name='mock',supports_images=False,generate_with_tools=generate)
        def runner():
            return AfterSalesAgentRunner(main.get_settings(),provider=provider)

        with (patch.object(main,'get_gmail_client',side_effect=lambda: clients[main.get_settings().support_email]),
              patch.object(main,'get_agent_runner',side_effect=runner),
              patch.object(review_routes,'start_selected_job'),
              patch('app.inquiry_resolution.resolve',AsyncMock(return_value={'models':[],'resolution_status':'resolved'})),
              patch('app.customer_erp.prepare',AsyncMock(return_value={'status':'not_needed','orders':[]}))):
            for box in boxes:
                email = box['email']
                client = clients[email]
                headers = self.h(box)
                endpoint = '/review/threads/t1/prepare-reply'
                with self.subTest(mailbox=box['id']):
                    selected = self.admin.post(endpoint,headers=headers,json={'confirmed':True})
                    self.assertEqual(selected.status_code,200,selected.text)
                    self.assertEqual(selected.json()['provisional']['language'],expected)
                    binding = mailboxes.current.set(mailboxes.bind(box))
                    try:
                        job_id = selected.json()['job_id']
                        queued = main.get_operations().get('job:'+job_id)
                        self.assertEqual(queued['payload']['reply_language'],'auto')
                        self.assertTrue(asyncio.run(main.run_one_job(job_id)))
                        self.assertEqual(len(client.created),1,main.get_operations().get('job:'+job_id))
                        self.assertEqual(check_output(client.created[0]['reply_body'],expected),'match')
                        self.assertIn(f'({expected})', prompts[-1])
                        for request in requests:
                            self.assertIn(request,prompts[-1])
                        history=review_routes.archive()
                        saved_evidence=history.draft_evidence(view['id'],view)
                        self.assertEqual(saved_evidence['requested_language'],'auto')
                        self.assertEqual(saved_evidence['target_reply_language'],expected)
                        # A prior accepted English generation may have come from the old
                        # mailbox fallback. Its recorded choice must never set the next target.
                        history.event('t1',view['id'],'edited',dict(
                            parent_message_id='m-t1',requested_language='en',target_reply_language='en'))
                    finally:
                        mailboxes.current.reset(binding)

                    client.find_workbench_draft.return_value = client.read_review_draft.return_value
                    count = len(prompts)
                    response = self.admin.post(endpoint,headers=headers,json={'confirmed':True})
                    self.assertEqual(response.status_code,200,response.text)
                    saved = response.json()
                    self.assertEqual(saved['status'],'ready')
                    self.assertEqual(saved['draft']['body'],view['body'])
                    self.assertTrue(saved['draft']['language_mismatch'])
                    self.assertEqual(saved['draft']['requested_language'],'en')
                    self.assertEqual(saved['draft']['target_reply_language'],expected)
                    self.assertEqual(len(prompts),count)
                    for requested, target in [(None,expected),('en','en'),('auto',expected)]:
                        payload = dict(confirmed=True,revision=view['revision'])
                        if requested is not None:
                            payload['reply_language']=requested
                        rewritten=self.admin.post('/review/drafts/draft-1/rewrite',headers=headers,json=payload)
                        self.assertEqual(rewritten.status_code,200,rewritten.text)
                        result=rewritten.json()
                        self.assertEqual(result['customer_language'],expected)
                        self.assertEqual(result['target_reply_language'],target)
                        self.assertEqual(check_output(result['body'],target),'match')
                        self.assertFalse(result['saved'])
                    self.assertEqual(client.read_review_draft.return_value['body'],view['body'])

    def test_background_scheduler_and_new_outbound_use_their_own_mailbox_settings(self):
        self.check_batch(DUTCH, 'nl')

    def test_background_scheduler_autodetects_russian(self):
        self.check_batch('Список песен иногда пуст. Как это исправить?', 'ru')

    def check_batch(self, inbound, expected):
        self.add()
        for box in mailboxes.all_boxes():
            with self.subTest(mailbox=box['id']):
                email=box['email']
                ops=mailboxes.operations(box)
                client=test_api.FakeGmail()
                client.get_profile=MagicMock(return_value={'emailAddress':email})
                runner=MagicMock()
                def simulate(context):
                    lang=context['reply_language']
                    return {**test_api.good_result(),'draft_reply':REPLIES[lang]}
                runner.process_ticket=AsyncMock(side_effect=simulate)
                runner.provider.generate_with_tools=AsyncMock(return_value=LLMGenerationResult(
                    json.dumps({'draft_reply':REPLIES['en']}),'mock','mock',[],[]))
                binding=mailboxes.current.set(mailboxes.bind(box))
                try:
                    with (patch.object(main,'get_gmail_client',return_value=client),
                          patch.object(main,'get_agent_runner',return_value=runner)):
                        for language,target in [(None,expected),('en','en')]:
                            state=ops.configure_auto_scan(email,True,60,3,True,language)
                            tid='batch-'+target
                            client.contexts[tid]={**test_api.context(tid),
                                'latest_received_ms':state['received_after_ms']+1000,
                                'turns':[dict(id='m-'+tid,role='customer',sender='alex@example.com',body=inbound+'\n'+QUOTE)]}
                            client.list_candidate_page=MagicMock(return_value={'thread_ids':[tid],'next_page_token':''})
                            ops.update_auto_scan(email,state['generation'],{'next_run_at':0})
                            queued=asyncio.run(main.automatic_scan_tick())
                            self.assertTrue(queued)
                            self.assertTrue(asyncio.run(main.run_one_job()))
                            context=runner.process_ticket.call_args.args[0]
                            self.assertEqual(context['requested_language'],language or 'auto')
                            self.assertEqual(context['reply_language'],target)
                            self.assertEqual(check_output(client.created[-1]['reply_body'],target),'match')
                        outbound=self.admin.post('/review/compose/assist',headers=self.h(box),
                            json={'body':DUTCH,'confirmed':True})
                        self.assertEqual(outbound.status_code,200,outbound.text)
                        self.assertEqual(outbound.json()['target_reply_language'],'en')
                        runner.provider.generate_with_tools.return_value = LLMGenerationResult(
                            json.dumps({'draft_reply':REPLIES['ru']}),'mock','mock',[],[])
                        composed=self.admin.post('/review/compose/assist',headers=self.h(box),
                            json={'body':'Уточните, когда пропадают песни.', 'reply_language':'auto', 'confirmed':True})
                        self.assertEqual(composed.status_code,200,composed.text)
                        self.assertEqual(composed.json()['target_reply_language'],'ru')
                finally:
                    mailboxes.current.reset(binding)
