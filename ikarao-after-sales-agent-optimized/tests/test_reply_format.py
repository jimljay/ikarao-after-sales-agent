"""Only newly generated customer replies receive the workbench layout."""
import asyncio
import unittest
from unittest.mock import MagicMock

import test_api
import test_workbench
from app import main, review_routes
from app.mail_display import DEFAULT_SIGNOFF, initial_reply_body, generated_reply_body
from app.reply_format import format_reply, generated_content, signed_reply
from app.reply_quality import THANKS_REPLIES, draft_readiness_error, review_quality

ISSUE = 'Thank you for describing the audio issue.'
PLAN = 'We can check the connection first.'
ASK = 'Could you confirm whether Bluetooth also cuts out?'
RAW = 'Dear Customer,\n' + ' '.join([ISSUE, PLAN, ASK]) + '\n\nBest regards,\nDraft Author'
EXPECTED = '\n\n'.join(['Hi Glenn,', ISSUE, PLAN, ASK])
SENDER = 'Glenn Rivera <buyer@example.test>'


class ReplyFormat(unittest.TestCase):
    def test_names_are_bound_to_the_recipient(self):
        for sender, greeting in [
            (SENDER, 'Hi Glenn,'), ('"Rivera, Glenn" <buyer@example.test>', 'Hi Glenn,'),
            ('=?utf-8?q?=C3=89lodie_Martin?= <buyer@example.test>', 'Hi Élodie,'),
            ('Anne-Marie Lee <buyer@example.test>', 'Hi Anne-Marie,'),
            ('buyer@example.test', 'Hello,'), ('A. Lee <buyer@example.test>', 'Hello,'),
            ('Sales Team <buyer@example.test>', 'Hello,'), ('Glenn7 <buyer@example.test>', 'Hello,'),
            ('Glenn <other@example.test>', 'Hello,'), ('One <one@example.test>, Two <two@example.test>', 'Hello,'),
        ]:
            with self.subTest(sender=sender):
                context = dict(sender=sender, sender_email='buyer@example.test',
                               turns=[{'from':'Old Name <old@example.test>'}, {'from':sender}])
                self.assertEqual(format_reply(ISSUE,context,'en'), greeting+'\n\n'+ISSUE)
        form = dict(sender=SENDER, sender_email='buyer@example.test',
                    turns=[{'from':'Website <no-reply@powerfulform.com>'}])
        self.assertEqual(format_reply(ISSUE,form,'en'), 'Hi Glenn,\n\n'+ISSUE)
        form['turns'] = [{'from':'Someone <other@example.test>'}]
        self.assertEqual(format_reply(ISSUE,form,'en'), 'Hello,\n\n'+ISSUE)

    def test_format_preserves_prose_lists_links_and_quotes(self):
        quote = '\n\nOn Tuesday, Guest wrote:\n> Hello,\n> Please keep my original text.'
        steps = '1. Check version 2.3.1. Please keep it installed.\n2. Visit https://example.test/a?b=2&n=7#help'
        body = 'Hello there, '+ISSUE+'\n\n\n'+steps+'\n\n'+ASK+'\n\nBest regards,\nIkarao Team'+quote
        context = {'sender':SENDER}
        formatted = format_reply(generated_content(body),context,'en')
        self.assertEqual(formatted, '\n\n'.join(['Hi Glenn,', ISSUE, steps, ASK])+quote)
        self.assertEqual(format_reply(generated_content(formatted),context,'en'),formatted)
        self.assertEqual(initial_reply_body(formatted).count(DEFAULT_SIGNOFF),1)
        self.assertEqual(generated_content('Hello,\n\nBest regards,\nIkarao Team'),'')
        self.assertEqual(generated_content('Hi-Fi audio works with this input.'),'Hi-Fi audio works with this input.')

    def test_short_replies_in_all_supported_languages(self):
        greetings = dict(en='Hello,', zh='您好！', de='Guten Tag,', nl='Hallo,', fr='Bonjour,',
                         es='Hola,', pt='Olá,', it='Buongiorno,', ja='こんにちは。', ko='안녕하세요.', ru='Здравствуйте!')
        for language, body in THANKS_REPLIES.items():
            with self.subTest(language=language):
                formatted = format_reply(body,{},language)
                self.assertEqual(formatted,greetings[language]+'\n\n'+body)
                self.assertFalse(review_quality({'body':initial_reply_body(formatted)},language)['language_mismatch'])
                self.assertFalse(draft_readiness_error(generated_content(formatted),language))

    def test_complete_terminal_signature_only(self):
        for signoff in ['此致，Ikarao团队', '此致，\nIkarao 团队', '此致\nIkarao 客户支持团队',
                        'Kind regards,\r\nIkarao Team', DEFAULT_SIGNOFF]:
            with self.subTest(signoff=signoff):
                text = ISSUE+'\n'+signoff
                self.assertTrue(signed_reply(text))
                self.assertEqual(generated_content(text), ISSUE)
                self.assertEqual(generated_content(generated_reply_body(text)), ISSUE)
        for text in ['We spoke to the Ikarao Team', '段落提到此致，Ikarao团队',
                     '> 此致，\n> Ikarao团队', '此致，\nIkarao团队\n后续问题', 'Kind regards,\nGlenn']:
            self.assertFalse(signed_reply(text))


class ReplyRoutes(unittest.TestCase):
    ready = test_api.TestAPI.ready
    setUp = test_workbench.TestWorkbench.setUp
    tearDown = test_workbench.TestWorkbench.tearDown

    def test_cancel_order_existing_chinese_draft_is_not_overwritten_or_signed_twice(self):
        from app.reply_quality import target_language
        subject='Re: Order #IKA9088 confirmed'
        mail='I ordered the wrong item yesterday. Please cancel the order before it ships. Thank you.'
        turn={'id':'m-t1','role':'customer','from':SENDER,'sender':SENDER,'subject':subject,
              'body':mail+'\n\nOn Monday, Shop wrote:\n> Order #IKA9088 confirmed'}
        ctx=self.gmail.contexts['t1']
        ctx.update(sender=SENDER,sender_email='buyer@example.test',subject=subject,turns=[turn])
        original='您好，\n\n已收到您取消订单的请求，需要先核实当前订单状态。\n\n此致，\nIkarao团队'
        self.data.update(subject=subject,turns=[turn],body=original,created_by_agent=False,composer_saved=False,
                         latest_customer_message_id='m-t1',to=SENDER)
        self.assertEqual(target_language([turn],'auto'),'en')
        self.gmail.find_workbench_draft=MagicMock(return_value=self.data)
        asyncio.run(main.handle_thread('t1',workbench_prepare=True,expected_message_id='m-t1'))
        self.runner.process_ticket.assert_not_awaited()
        existing=self.client.get('/review/drafts/r1',headers=test_api.HEADERS).json()
        self.assertTrue(existing['language_mismatch'])
        self.assertEqual(existing['editor_body'],original)
        saved=self.client.put('/review/settings',headers=test_api.HEADERS,
            json=dict(section='signature',scope='personal',signature=DEFAULT_SIGNOFF,revision=0))
        self.assertEqual(saved.status_code,200,saved.text)
        for body, expected in [(original,original),(ISSUE,ISSUE+'\n\n'+DEFAULT_SIGNOFF)]:
            preview=self.client.post('/review/drafts/r1/prepare-send',headers=test_api.HEADERS,json=dict(
                revision=self.data['revision'],thread_revision=self.data['thread_revision'],body_mode='reply',
                body=body,signature_revision=1,upload_ids=[]))
            self.assertEqual(preview.status_code,200,preview.text)
            self.assertEqual(preview.json()['draft']['reply_body'],expected)
        for choice,target,raw,prefix in [
            ('auto','en','We received your cancellation request for order #IKA9088. We will check its status first.','Hi Glenn,'),
            ('zh','zh','已收到您取消订单的请求。我们会先核实订单状态，再告知您结果。\n\n此致，\nIkarao团队','Glenn，您好！')]:
            self.runner.process_ticket.return_value=dict(test_api.good_result(),draft_reply=raw)
            response=self.client.post('/review/drafts/r1/rewrite',headers=test_api.HEADERS,
                json={'revision':self.data['revision'],'reply_language':choice,'confirmed':True})
            self.assertEqual(response.status_code,200,response.text)
            prompt=self.runner.process_ticket.call_args.args[0]
            self.assertEqual(prompt['requested_language'],choice)
            self.assertEqual(target_language(prompt['turns'],prompt['requested_language']),target)
            self.assertTrue(response.json()['editor_body'].startswith(prefix+'\n\n'),response.text)
            self.assertNotIn('此致',response.json()['editor_body'])
            self.assertEqual(response.json()['body'].count('Ikarao Team'),1)
        self.assertEqual(self.data['body'],original)
        self.gmail.update_review_draft.assert_not_called()
        self.gmail.send_review_snapshot.assert_not_called()

    def test_selection_then_saved_editor_and_rewrite_preview(self):
        ctx = self.gmail.contexts['t1']
        ctx.update(sender=SENDER, sender_email='buyer@example.test',
                   turns=[{'id':'m-t1','role':'customer','from':SENDER,'body':'Why does the sound cut out?'}])
        self.gmail.find_workbench_draft = MagicMock(return_value=None)
        self.runner.process_ticket.return_value = dict(test_api.good_result(), draft_reply=RAW)
        result = asyncio.run(main.handle_thread('t1',workbench_prepare=True,expected_message_id='m-t1'))
        body = self.gmail.created[0]['reply_body']
        self.assertEqual(body,EXPECTED+'\n\n'+DEFAULT_SIGNOFF)
        value = dict(self.data,body=body,id=result['draft_id'],created_by_agent=True,turns=ctx['turns'])
        self.assertEqual(asyncio.run(review_routes.draft_details(value))['editor_body'],EXPECTED)
        previous = 'Hello Pat,\nMy own text.\n\nKind regards,\nCustom Name'
        self.data.update(body=previous,composer_saved=True,body_version='v2')
        self.gmail.find_workbench_draft.return_value = self.data
        asyncio.run(main.handle_thread('t1',workbench_prepare=True,expected_message_id='m-t1'))
        self.runner.process_ticket.assert_awaited_once()
        self.assertEqual(asyncio.run(review_routes.draft_details(self.data))['editor_body'],previous)
        self.runner.process_ticket.return_value = dict(test_api.good_result(),draft_reply=RAW)
        response = self.client.post('/review/drafts/r1/rewrite',headers=test_api.HEADERS,
                                    json={'revision':self.data['revision'],'reply_language':'en','confirmed':True})
        self.assertEqual(response.status_code,200,response.text)
        self.assertEqual(response.json()['editor_body'],EXPECTED)
        self.assertFalse(response.json()['saved'])
        self.assertEqual(self.data['body'],previous)
        self.gmail.update_review_draft.assert_not_called()
        self.gmail.send_review_snapshot.assert_not_called()
