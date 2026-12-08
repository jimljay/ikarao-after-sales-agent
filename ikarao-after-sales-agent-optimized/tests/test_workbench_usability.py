"""Usability regressions using synthetic mail/model/Gmail only."""
import asyncio
import unittest
from unittest.mock import MagicMock

import test_api
import test_workbench
from app import main
from app.reply_quality import draft_readiness_error


class TestWorkbenchUsability(unittest.TestCase):
    ready = test_api.TestAPI.ready
    setUp = test_workbench.TestWorkbench.setUp
    tearDown = test_workbench.TestWorkbench.tearDown

    def test_four_digit_account_creation_login_and_password_change(self):
        response = self.client.post('/review/users', headers=test_api.HEADERS, json={
            'username':'test.admin','name':'Admin','role':'admin','password':'4829'})
        self.assertEqual(response.status_code,200)
        origin={'Origin':'http://testserver'}
        self.assertEqual(self.client.post('/review/connect',headers=origin,json={
            'username':'test.admin','password':'4829'}).status_code,200)
        self.assertEqual(self.client.post('/review/password',headers=origin,json={
            'current':'4829','password':'5938'}).status_code,200)
        self.assertEqual(self.client.get('/review/drafts').status_code,401)
        self.assertEqual(self.client.post('/review/connect',headers=origin,json={
            'username':'test.admin','password':'5938'}).status_code,200)
        # Four digits are supported, but no default PIN is created for anyone.
        self.assertEqual(self.client.post('/review/connect',headers=origin,json={
            'username':'test.admin','password':'0000'}).status_code,401)

    def test_launch_initialization_starts_new_mail_only_once_and_preserves_pause(self):
        path='/review/automation/initialize'
        self.assertEqual(self.client.post(path,json={'confirmed':True}).status_code,401)
        self.assertEqual(self.client.post(path,headers=test_api.HEADERS,json={'confirmed':False}).status_code,422)
        first=self.client.post(path,headers=test_api.HEADERS,json={'confirmed':True}).json()
        self.assertTrue(first['enabled']);self.assertEqual(first['interval_seconds'],60)
        self.assertEqual(first['max_threads'],3);self.assertEqual(first['reply_language'],'auto')
        self.assertTrue(first['received_after_ms'])
        again=self.client.post(path,headers=test_api.HEADERS,json={'confirmed':True}).json()
        self.assertEqual(again['received_after_ms'],first['received_after_ms'])
        self.client.put('/review/automation',headers=test_api.HEADERS,json={'enabled':False,'confirmed':True})
        again=self.client.post(path,headers=test_api.HEADERS,json={'confirmed':True}).json()
        self.assertFalse(again['enabled'])
        self.assertEqual(again['received_after_ms'],first['received_after_ms'])
        self.runner.process_ticket.assert_not_called()
        self.gmail.send_review_draft.assert_not_called()

    def test_pause_before_configuration_is_not_undone_by_later_launch(self):
        self.client.put('/review/automation',headers=test_api.HEADERS,json={'enabled':False,'confirmed':True})
        result=self.client.post('/review/automation/initialize',headers=test_api.HEADERS,json={'confirmed':True})
        self.assertFalse(result.json()['enabled'])

    def test_manually_saved_gmail_notes_do_not_appear_as_ready_ai_replies(self):
        self.data['body']='X2a好评\nBest Regards\nIkarao Team\nQuick start\nhttps://example.com'
        response=self.client.get('/review/drafts',headers=test_api.HEADERS).json()
        self.assertEqual(response['drafts'],[])
        self.assertEqual(response['hidden_legacy_count'],1)
        self.runner.process_ticket.assert_not_called()
        self.gmail.update_review_draft.assert_not_called()

    def test_bad_model_reply_is_not_saved_as_customer_draft(self):
        for text in ['X2a好评\nBest Regards\nIkarao Team','Best regards,\nIkarao Team',
                     'Hi Alex, 我们已经批准退款，请核查。 Thank you for contacting our support team.']:
            self.runner.process_ticket.return_value={**test_api.good_result(),'draft_reply':text}
            with self.assertRaises(RuntimeError):
                asyncio.run(main.handle_thread('t1'))
        self.assertEqual(self.gmail.created,[])
        self.assertEqual(self.client.get('/review/sent',headers=test_api.HEADERS).json()['total'],0)

    def test_ready_draft_then_human_send_moves_into_sent_only(self):
        made=asyncio.run(main.handle_thread('t1'))
        self.assertEqual(made['action'],'draft_created')
        self.assertEqual(self.runner.process_ticket.call_args.args[0]['reply_language'],'en')
        self.data['id']=made['draft_id']
        self.assertEqual(self.client.get('/review/drafts',headers=test_api.HEADERS).json()['drafts'][0]['id'],made['draft_id'])
        self.assertEqual(self.client.get('/review/sent',headers=test_api.HEADERS).json()['total'],0)
        self.assertEqual(self.client.get('/review/history',headers=test_api.HEADERS).json()['total'],1)
        # Merely opening the page/list never calls the model again.
        self.client.get('/workbench');self.client.get('/review/drafts',headers=test_api.HEADERS)
        self.assertEqual(self.runner.process_ticket.call_count,1)
        approval=self.client.post('/review/drafts/'+made['draft_id']+'/prepare-send',headers=test_api.HEADERS,
                                  json={'revision':test_workbench.REV,'thread_revision':test_workbench.THREAD}).json()
        response=self.client.post('/review/drafts/'+made['draft_id']+'/send',headers=test_api.HEADERS,
                                  json={'token':approval['token'],'confirmed':True})
        self.assertEqual(response.json()['status'],'sent')
        self.assertEqual(self.client.get('/review/sent',headers=test_api.HEADERS).json()['total'],1)
        self.gmail.send_review_snapshot.assert_called_once()

    def test_existing_manual_draft_is_never_overwritten_by_background_generation(self):
        self.gmail.thread_has_draft_for_rfc_id=MagicMock(return_value=True)
        result=asyncio.run(main.handle_thread('t1'))
        self.assertEqual(result['reason'],'draft_already_exists')
        self.runner.process_ticket.assert_not_called()
        self.gmail.update_review_draft.assert_not_called()

    def test_english_reply_can_include_a_relevant_link_and_private_internal_note(self):
        body='[INTERNAL NOTE: 需要人工审核]\n\n---\n\nHi Alex, please follow the activation tutorial: https://example.com/tutorial\n\nBest regards,\nIkarao Support'
        self.assertEqual(draft_readiness_error(body,'en'),'')

    def test_mailbox_provenance_survives_an_unavailable_local_history(self):
        self.data['created_by_agent']=True
        result=self.client.get('/review/drafts',headers=test_api.HEADERS).json()
        self.assertEqual(result['drafts'][0]['draft_source'],'agent')
        result=self.client.get('/review/drafts/r1',headers=test_api.HEADERS).json()
        self.assertEqual(result['draft_source'],'agent')

    def test_staff_can_view_automation_but_cannot_change_it(self):
        self.client.post('/review/users',headers=test_api.HEADERS,json={
            'username':'test.staff','name':'Staff','role':'staff','password':'4829'})
        origin={'Origin':'http://testserver'}
        self.client.post('/review/connect',headers=origin,json={'username':'test.staff','password':'4829'})
        self.assertEqual(self.client.get('/review/automation').status_code,200)
        self.assertEqual(self.client.post('/review/automation/initialize',headers=origin,json={'confirmed':True}).status_code,403)
        self.assertEqual(self.client.put('/review/automation',headers=origin,json={'confirmed':True,'enabled':True}).status_code,403)
        self.assertFalse(self.ops.auto_scan('support@ikarao.com')['enabled'])
