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
        self.assertNotIn('effective_signature',get('/review/settings'))
        self.assertNotIn('signature',get('/review/drafts/r1/composer'))
        self.assertEqual(get('/review/drafts/r1')['reply_body'],authored+'\n\nBest regards,\nIkarao Team')
        def preview(**changes):
            view=get('/review/drafts/r1')
            response=self.client.post('/review/drafts/r1/prepare-send',headers=test_api.HEADERS,
                json=dict(revision=view['revision'],thread_revision=view['thread_revision'],**changes))
            self.assertEqual(response.status_code,200,response.text)
            return response.json()
        old=preview()
        self.assertEqual(split_quoted_content(old['draft']['body'])[0],authored+'\n\nBest regards,\n'+REPLY_SIGNATURE)
        mime.drafts.update.assert_not_called()
        current=preview(body='An unsaved answer.\n\nBest regards,\nAlex',upload_ids=[],signature='Agent Override',
                        tracking=True)
        final=current['draft']['body']
        self.assertIn('> Old Customer',final)
        self.assertEqual(split_quoted_content(final)[0],'An unsaved answer.\n\nBest regards,\nAlex')
        response=self.client.post('/review/drafts/r1/send',headers=test_api.HEADERS,
                                  json={'token':current['token'],'confirmed':True})
        self.assertEqual(response.status_code,200,response.text)
        raw=mime.drafts.send.call_args.kwargs['body']['message']['raw']
        self.assertEqual(raw,self.gmail.send_review_snapshot.call_args.args[-1])
        message=BytesParser(policy=policy.default).parsebytes(base64.urlsafe_b64decode(raw))
        self.assertEqual(message.get_body(('plain',)).get_content().rstrip(),final.rstrip())
        for part in ('plain','html'):
            value=message.get_body((part,)).get_content()
            self.assertNotIn(REPLY_SIGNATURE,value)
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
            metadata.pop('body_format')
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


class EditableBodyPersistence(unittest.TestCase):
    setUp=test_workbench.TestReviewMime.setUp

    def test_plain_mime_save_reopen_preserves_exact_input_with_or_without_links(self):
        from app.mail_display import with_attachment_links
        from app.review_mail import update_draft, read_draft
        block='Files (download links valid for 30 days):\nTest.zip: https://example.test/files/download'
        for text in ('No custom signature.', 'My closing\n署名', 'Keep my blank lines.\n\n',
                     'No extra line\n\nIkarao Team','末尾换行\r\n\r\nIkarao Team\r\n'):
            for links in ('',block):
                with self.subTest(text=text, links=bool(links)):
                    before=read_draft(self.g,'r1')
                    full=with_attachment_links(text,links)
                    saved=update_draft(self.g,'r1',before['revision'],full,{'uploads':[],'footer':links})
                    self.assertEqual(saved['body'],full)
                    self.assertEqual(saved['reply_body'],text)
                    again=read_draft(self.g,'r1')
                    self.assertEqual(again['reply_body'],text)
                    self.assertTrue(again['editable_body'])
                    raw=BytesParser(policy=policy.default).parsebytes(base64.urlsafe_b64decode(self.raw['message']['raw']))
                    self.assertEqual(raw.get_body(('plain',)).get_content(),full)
                    self.assertIsNone(raw.get('X-Ikarao-Signature'))
                    if links and text.rstrip().endswith('Ikarao Team'):
                        self.assertLess(full.index(links),full.index('Ikarao Team'))
        self.drafts.send.assert_not_called()

    def test_user_newlines_preceding_a_quote_stay_in_the_editor(self):
        from app.review_mail import read_draft, update_draft
        quote='\n\nOn Tuesday, Alex wrote:\n> Historical signature: Alice'
        for authored in ('Reviewed.', 'Reviewed.\n', 'Reviewed.\n\n',
                         'You wrote:\nOn Monday, Alex wrote:\n> Please help.\nMy answer.\n\nIkarao Team'):
            view=read_draft(self.g,'r1')
            saved=update_draft(self.g,'r1',view['revision'],authored+quote,
                               {'uploads':[],'footer':'','quote_chars':len(quote)})
            self.assertEqual(saved['reply_body'],authored)
            self.assertEqual(saved['quoted_body'],quote)
            self.assertEqual(saved['body'],authored+quote)
        self.drafts.send.assert_not_called()

    def test_html_only_multipart_gets_exact_plain_body_and_keeps_attachment(self):
        from app.review_mail import read_draft, update_draft
        self.message.get_payload()[0].set_payload([self.message.get_body(('html',))])
        self.raw['message']['raw']=base64.urlsafe_b64encode(self.message.as_bytes()).decode()
        text='原有 HTML 稿。\n\n自定义结尾\n\n'
        before=read_draft(self.g,'r1')
        reopened=update_draft(self.g,'r1',before['revision'],text,{'footer':'','uploads':[],'quote_chars':0})
        self.assertEqual(reopened['reply_body'],text)
        message=BytesParser(policy=policy.default).parsebytes(base64.urlsafe_b64decode(self.raw['message']['raw']))
        self.assertEqual(message.get_body(('plain',)).get_content(),text)
        self.assertIn('自定义结尾',message.get_body(('html',)).get_content())
        self.assertEqual(next(message.iter_attachments()).get_payload(decode=True),b'original attachment bytes')


class ExistingCourtesy(unittest.TestCase):
    def test_default_and_recognized_existing_names(self):
        from app.mail_display import initial_reply_body, migrate_authored_signoff, signoff_only
        self.assertEqual(initial_reply_body('Thank you.'),'Thank you.\n\nBest regards,\nIkarao Team')
        for closing in ('Best regards,','Kind regards,','Take care,','Warmest regards,','敬具','Cordialement,'):
            body='Your screen says cpy.\n\n'+closing+'\ncpy'
            self.assertEqual(migrate_authored_signoff(body),'Your screen says cpy.\n\n'+closing+'\nIkarao Team')
            self.assertTrue(signoff_only(closing+'\nIkarao Team'))
        self.assertEqual(migrate_authored_signoff('Answer.\n\nIkarao Team',existing_only=True),
                         'Answer.\n\nBest regards,\nIkarao Team')
        self.assertEqual(migrate_authored_signoff('Custom, no signature.\n',existing_only=True),
                         'Custom, no signature.\n')
        self.assertEqual(migrate_authored_signoff('Panel label:\nIkarao Team',existing_only=True),
                         'Panel label:\nIkarao Team')

    def test_known_template_and_quote_do_not_leak_a_personal_name(self):
        from app import review_routes
        from unittest.mock import patch
        for courtesy in ('Kind regards,','With appreciation and respect,'):
            legacy=courtesy+'\ncpy'
            quote='\n\nOn Tuesday, Alex wrote:\n> Best regards,\n> cpy'
            view={'body':'Please keep the line labelled cpy.\n\n'+legacy+quote,
                  'managed_footer':legacy,'saved_signature':legacy}
            with patch.object(review_routes,'archive') as archive:
                archive.return_value.machine_signature.return_value=''
                self.assertEqual(review_routes.editable_draft_body(view),
                                 'Please keep the line labelled cpy.\n\n'+courtesy+'\nIkarao Team')
        manual='Reply.\n\nCheers,\nSomeone Else\n'
        self.assertEqual(review_routes.editable_draft_body({'body':manual,'editable_body':True,'body_version':'v2'}),
                         manual)

    def test_links_precede_the_entire_courtesy_and_round_trip(self):
        from app.mail_display import with_attachment_links, without_managed_block
        for courtesy in ('Best regards,','Kind regards,','Yours faithfully,','With appreciation and respect,'):
            tail=courtesy+'\r\nIkarao Team\r\n'
            body='Answer.\r\n\r\n'+tail
            full=with_attachment_links(body,'Files:\nexample.zip')
            self.assertEqual(full,'Answer.\r\n\r\nFiles:\nexample.zip\n\n'+tail)
            self.assertEqual(without_managed_block(full,'Files:\nexample.zip',editable=True),body)
