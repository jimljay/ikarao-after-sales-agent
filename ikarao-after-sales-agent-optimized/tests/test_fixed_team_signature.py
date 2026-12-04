"""Exercise legacy and current clients with real MIME assembly and a fake Gmail transport."""
import base64
from email import policy
from email.parser import BytesParser
import unittest

import test_api
import test_workbench
from app import feature_routes, review_mail
from app.mail_display import REPLY_SIGNATURE, split_generated_signature, split_quoted_content


class FixedTeamSignature(unittest.TestCase):
    ready = test_api.TestAPI.ready
    setUp = test_workbench.TestWorkbench.setUp
    tearDown = test_workbench.TestWorkbench.tearDown

    def test_saved_legacy_and_unsaved_supplement_preview_exact_mime_and_quote(self):
        mime = test_workbench.TestReviewMime()
        mime.setUp()
        quote = '\n\nOn Tuesday, Alex wrote:\n> Best regards,\n> Old Customer'
        legacy = 'Best regards,\nPersonal Legacy'
        authored = '个人手写的内容，包含对 Ikarao Team 的提及。'
        mime.message['X-Ikarao-Composer']='v1'
        for key in ('X-Ikarao-Managed-Footer','X-Ikarao-Signature'):
            mime.message[key]=base64.urlsafe_b64encode(legacy.encode()).decode()
        mime.message['X-Ikarao-Draft-Source']='human-supplement-v1'
        mime.message.get_body(('plain',)).set_content(authored+'\n\n'+legacy+quote)
        mime.raw['message']['raw']=base64.urlsafe_b64encode(mime.message.as_bytes()).decode()
        mime.drafts.send.return_value.execute.return_value={'id':'fake-only','threadId':'t1'}
        self.gmail.read_review_draft.side_effect=lambda did:review_mail.read_draft(mime.g,did)
        self.gmail.prepare_review_snapshot.side_effect=lambda *args:review_mail.prepare_snapshot(mime.g,*args)
        self.gmail.send_review_snapshot.side_effect=lambda *args:review_mail.send_snapshot(mime.g,*args)
        self.gmail.update_review_draft.side_effect=lambda *args:review_mail.update_draft(mime.g,*args)
        f=feature_routes.store()
        for uid,name in [('*','Company Legacy'),('operator','Staff Legacy')]:
            f.put_settings(uid,{'use_personal':True,'signature':name},0)
        get=lambda path:self.client.get(path,headers=test_api.HEADERS).json()
        self.assertEqual(get('/review/settings')['effective_signature'],REPLY_SIGNATURE)
        self.assertEqual(get('/review/drafts/r1/composer')['signature'],REPLY_SIGNATURE)
        def preview(**changes):
            view=get('/review/drafts/r1')
            response=self.client.post('/review/drafts/r1/prepare-send',headers=test_api.HEADERS,
                json=dict(revision=view['revision'],thread_revision=view['thread_revision'],**changes))
            self.assertEqual(response.status_code,200,response.text)
            return response.json()
        old=preview()
        self.assertEqual(split_quoted_content(old['draft']['body'])[0],authored+'\n\n'+REPLY_SIGNATURE)
        mime.drafts.update.assert_not_called()
        current=preview(body='An unsaved answer.\n\nBest regards,\nAlex',upload_ids=[],signature='Agent Override',
                        tracking=True)
        final=current['draft']['body']
        self.assertIn('> Old Customer',final)
        self.assertEqual(split_quoted_content(final)[0],'An unsaved answer.\n\nIkarao Team')
        response=self.client.post('/review/drafts/r1/send',headers=test_api.HEADERS,
                                  json={'token':current['token'],'confirmed':True})
        self.assertEqual(response.status_code,200,response.text)
        raw=mime.drafts.send.call_args.kwargs['body']['message']['raw']
        self.assertEqual(raw,self.gmail.send_review_snapshot.call_args.args[-1])
        message=BytesParser(policy=policy.default).parsebytes(base64.urlsafe_b64decode(raw))
        self.assertEqual(message.get_body(('plain',)).get_content().rstrip(),final.rstrip())
        for part in ('plain','html'):
            value=message.get_body((part,)).get_content()
            self.assertEqual(value.count(REPLY_SIGNATURE),1)
            self.assertIn('Old Customer',value)
            for name in ['Personal Legacy','Company Legacy','Staff Legacy','Agent Override']:
                self.assertNotIn(name,value)
        self.assertEqual(next(message.iter_attachments()).get_payload(decode=True),b'original attachment bytes')
        self.gmail.send_review_draft.assert_not_called()

    def test_old_approval_with_prior_footer_requires_a_new_human_preview(self):
        import json
        preview=self.prepare_saved()
        f=feature_routes.store()
        token=preview['token']
        with f.db() as db:
            raw=db.execute('SELECT metadata FROM send_previews WHERE token=?',(token,)).fetchone()[0]
            metadata=json.loads(raw)
            metadata['view'].pop('signature_policy')
            db.execute('UPDATE send_previews SET metadata=? WHERE token=?',(json.dumps(metadata),token))
        response=self.client.post('/review/drafts/r1/send',headers=test_api.HEADERS,
                                  json={'token':token,'confirmed':True})
        self.assertEqual(response.status_code,409)
        self.gmail.send_review_snapshot.assert_not_called()

    def prepare_saved(self):
        response=self.client.post('/review/drafts/r1/prepare-send',headers=test_api.HEADERS,
            json={'revision':self.data['revision'],'thread_revision':self.data['thread_revision']})
        self.assertEqual(response.status_code,200,response.text)
        return response.json()

    def test_new_model_body_loses_team_and_personal_signoffs_only_at_end(self):
        for body,tail in [('Your reference is Ikarao Team.', 'Best regards,\nMia'),
                          ('已经收到您提供的照片。','祝好，\nIkarao 客户支持团队'),
                          ('Merci pour ces précisions.', "Cordialement,\nL’équipe Ikarao"),
                          ('Danke für Ihre Rückmeldung.', 'Mit freundlichen Grüßen\nIkarao-Team')]:
            with self.subTest(tail=tail):
                self.assertEqual(split_generated_signature(body+'\n\n'+tail)[0],body)
                self.assertEqual(split_generated_signature(body)[0],body)
