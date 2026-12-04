"""Synthetic Gmail only: direct send must not quietly save/cancel editor changes."""
import base64
import time
import unittest
from email import policy
from email.parser import BytesParser
from unittest.mock import MagicMock,patch

import test_api
import test_workbench
from app import feature_routes,review_routes,review_mail


class TestDirectSend(unittest.TestCase):
    ready=test_api.TestAPI.ready
    setUp=test_workbench.TestWorkbench.setUp
    tearDown=test_workbench.TestWorkbench.tearDown

    def configure(self):
        def snapshot(did,revision,thread_revision,body,options):
            view=review_mail.validate_view({**self.data,'body':body,'tracking_enabled':bool(options and options.get('pixel'))})
            return {'view':view,'raw':base64.urlsafe_b64encode(body.encode()).decode()}
        self.gmail.prepare_review_snapshot=MagicMock(side_effect=snapshot)
        self.gmail.send_review_snapshot=MagicMock(return_value={'message_id':'sent-current','thread_id':'t1'})

    def preview(self,body='The new edited reply, not yet saved.'):
        self.configure()
        return self.client.post('/review/drafts/r1/prepare-send',headers=test_api.HEADERS,json={
            'revision':self.data['revision'],'thread_revision':self.data['thread_revision'],
            'body':body,'body_mode':'reply','upload_ids':[],'signature':'Best regards,\nIkarao Team','tracking':True})

    def final(self,token,**extras):
        return self.client.post('/review/drafts/r1/send',headers=test_api.HEADERS,json={'token':token,'confirmed':True,**extras})

    def test_preview_unsaved_content_does_not_update_draft_or_history(self):
        original=self.data['body'];response=self.preview()
        self.assertEqual(response.status_code,200,response.text)
        view=response.json()['draft'];self.assertIn('new edited reply',view['body'])
        self.assertEqual(self.data['body'],original)
        self.assertNotIn('raw',response.json())
        self.gmail.update_review_draft.assert_not_called();self.gmail.send_review_snapshot.assert_not_called()
        self.assertEqual(self.client.get('/review/history/t1',headers=test_api.HEADERS).status_code,404)

    def test_cancel_preview_discards_temporary_intent_and_leaves_original(self):
        token=self.preview().json()['token'];original=self.data['body']
        response=self.client.delete('/review/send-previews/'+token,headers=test_api.HEADERS)
        self.assertEqual(response.status_code,200)
        self.assertFalse((feature_routes.store().preview_folder()/token).exists())
        self.assertEqual(self.final(token).status_code,409)
        self.assertEqual(self.data['body'],original)
        self.gmail.update_review_draft.assert_not_called();self.gmail.send_review_snapshot.assert_not_called()

    def test_final_confirm_sends_captured_content_once_without_prior_save(self):
        token=self.preview().json()['token']
        response=self.final(token,body='Attempted content change after preview')
        self.assertEqual(response.status_code,200,response.text)
        raw=self.gmail.send_review_snapshot.call_args.args[3]
        self.assertIn('new edited reply',base64.urlsafe_b64decode(raw).decode())
        self.assertNotIn('Attempted',base64.urlsafe_b64decode(raw).decode())
        self.gmail.update_review_draft.assert_not_called();self.gmail.send_review_draft.assert_not_called()
        self.assertEqual(self.final(token).status_code,200)
        self.gmail.send_review_snapshot.assert_called_once()
        record=self.client.get('/review/history/t1',headers=test_api.HEADERS).json()
        self.assertEqual([e['action'] for e in record['events']],['sent'])
        self.assertIn('new edited reply',record['events'][0]['data']['body'])
        self.assertFalse((feature_routes.store().preview_folder()/token).exists())

    def test_blank_supplement_can_send_nonempty_current_editor(self):
        self.data['body']=''
        response=self.preview('Additional information about your request.')
        self.assertEqual(response.status_code,200,response.text)
        self.assertEqual(self.final(response.json()['token']).status_code,200)
        self.gmail.update_review_draft.assert_not_called()

    def test_changed_thread_or_draft_blocks_confirmed_snapshot(self):
        for key in ['revision','thread_revision']:
            with self.subTest(key=key):
                token=self.preview().json()['token'];old=self.data[key];self.data[key]='f'*64
                self.assertEqual(self.final(token).status_code,409)
                self.gmail.send_review_snapshot.assert_not_called();self.data[key]=old

    def test_expired_snapshot_cannot_fall_back_to_sending_old_draft(self):
        token=self.preview().json()['token']
        with feature_routes.store().db() as db:db.execute('UPDATE send_previews SET expires=0 WHERE token=?',(token,))
        self.assertEqual(self.final(token).status_code,409)
        self.gmail.send_review_snapshot.assert_not_called();self.gmail.send_review_draft.assert_not_called()

    def test_changed_preview_file_is_rejected(self):
        token=self.preview().json()['token']
        (feature_routes.store().preview_folder()/token).write_text('corrupted')
        self.assertEqual(self.final(token).status_code,409)
        self.gmail.send_review_snapshot.assert_not_called()

    def test_snapshot_approval_is_safe_for_older_server_rollback(self):
        token=self.preview().json()['token']
        approval=self.ops.claim_human_send('support@ikarao.com','r1',token)
        self.assertEqual(approval['source_revision'],self.data['revision'])
        self.assertNotEqual(approval['revision'],self.data['revision'])

    def test_snapshot_send_timeout_is_not_automatically_retried(self):
        token=self.preview().json()['token'];self.gmail.send_review_snapshot.side_effect=TimeoutError()
        self.assertEqual(self.final(token).status_code,502)
        self.assertEqual(self.final(token).status_code,409)
        self.gmail.send_review_snapshot.assert_called_once()

    def test_supplement_reuses_saved_reply_without_any_model_generation(self):
        self.data.update(manual_supplement=True,body='Saved supplemental information.',latest_rfc_id='<support@example.com>',
                         turns=[{'id':'m1','sender':'customer@example.com','body':'Question'},
                                {'id':'m2','sender':'support@ikarao.com','body':'Answer','is_support':True}])
        self.gmail.prepare_manual_supplement=MagicMock(return_value=dict(self.data))
        path='/review/threads/t1/supplement'
        first=self.client.post(path,headers=test_api.HEADERS,json={'confirmed':True})
        self.assertEqual(first.status_code,200,first.text)
        second=self.client.post(path,headers=test_api.HEADERS,json={'confirmed':True})
        self.assertEqual(second.status_code,200,second.text)
        self.assertEqual(second.json()['draft']['body'],'Saved supplemental information.')
        self.gmail.prepare_manual_supplement.assert_called_once();self.runner.process_ticket.assert_not_called()
        self.gmail.update_review_draft.assert_not_called();self.gmail.send_review_draft.assert_not_called()

    def test_supplement_rejects_new_customer_reply(self):
        self.gmail.prepare_manual_supplement=MagicMock()
        response=self.client.post('/review/threads/t1/supplement',headers=test_api.HEADERS,json={'confirmed':True})
        self.assertEqual(response.status_code,409)
        self.gmail.prepare_manual_supplement.assert_not_called();self.runner.process_ticket.assert_not_called()


class TestSnapshotMime(unittest.TestCase):
    setUp=test_workbench.TestReviewMime.setUp

    def test_gmail_final_send_receives_new_mime_without_drafts_update(self):
        self.drafts.send().execute.return_value={'id':'synthetic-sent','threadId':'t1'}
        self.drafts.send.reset_mock()
        before=review_mail.read_draft(self.g,'r1')
        raw_before=self.raw['message']['raw']
        snapshot=review_mail.prepare_snapshot(self.g,'r1',before['revision'],before['thread_revision'],'Edited at send time')
        self.assertEqual(self.raw['message']['raw'],raw_before);self.drafts.update.assert_not_called();self.drafts.send.assert_not_called()
        result=review_mail.send_snapshot(self.g,'r1',before['revision'],before['thread_revision'],snapshot['raw'])
        self.assertEqual(result['message_id'],'synthetic-sent');self.drafts.update.assert_not_called()
        sent=self.drafts.send.call_args.kwargs['body']
        self.assertEqual(sent['id'],'r1');self.assertEqual(sent['message']['threadId'],'t1')
        mime=BytesParser(policy=policy.default).parsebytes(base64.urlsafe_b64decode(sent['message']['raw']))
        self.assertEqual(mime.get_body(('plain',)).get_content().strip(),'Edited at send time')
        self.assertEqual(next(mime.iter_attachments()).get_filename(),'invoice.pdf')
        self.assertEqual(str(mime['In-Reply-To']),'<m1@example.com>')

    def test_supplement_has_editable_signature_and_is_bound_to_latest_support_message(self):
        view={'thread_id':'t1','subject':'Help','latest_rfc_id':'<m2@example.com>',
              'turns':[{'sender':'alex@example.com','body':'Question'},
                       {'sender':'support@ikarao.com','body':'Answer','is_support':True}]}
        self.drafts.list().execute.return_value={'drafts':[]}
        self.drafts.create().execute.return_value={'id':'r1'}
        with patch('app.review_mail.read_thread',return_value=view),patch('app.review_mail.read_draft',return_value={'id':'r1'}):
            review_mail.prepare_supplement(self.g,'t1')
        sent=self.drafts.create.call_args.kwargs['body']
        mime=BytesParser(policy=policy.default).parsebytes(base64.urlsafe_b64decode(sent['message']['raw']))
        self.assertEqual(sent['message']['threadId'],'t1')
        self.assertEqual(str(mime['In-Reply-To']),'<m2@example.com>')
        self.assertEqual(str(mime['To']),'alex@example.com')
        self.assertEqual(mime.get_content(),'\n\nBest regards,\nIkarao Team')
        self.assertEqual(mime['X-Ikarao-Editable-Body'],'v2')
        self.drafts.send.assert_not_called()
