"""Authored language and promised media in a mailbox-scoped reply. All inputs synthetic."""
import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import test_api
from app import main
from app.agent_runner import AfterSalesAgentRunner
from app.attachment_reply import claims_video_received, promised_video
from app.llm_providers import LLMGenerationResult
from app.quick_reply import first_reply
from app.reply_format import format_reply, generated_content
from app.reply_quality import review_quality, target_language, mismatched_generated_language

MESSAGE = 'В приложении Karaokeе список песен иногда пуст. Страница исполнителя не открывается. Перезагрузка не помогла. Позже отправлю вам запись видео.'
EN = 'Thank you for explaining what happens on the artist page. Please let us know whether this happens on all pages.'
RU = 'Спасибо за уточнение. Мы понимаем, что список песен иногда пуст. Когда запись будет готова, её можно приложить к ответу.'
def customer(body, mid='test', sender='owner@example.test'):
    return dict(id=mid, role='customer', sender=sender, body=body)

class RussianReplyLanguage(unittest.TestCase):
    def test_language_history_filenames_preference_and_cache(self):
        quoted = MESSAGE + '\nС уважением,\nExample\nOn Monday, Example wrote:\n' + EN * 4
        turns = [customer('Please help.', 'old'), dict(role='support', body=EN), customer(quoted)]
        self.assertEqual(target_language(turns), 'ru')
        self.assertEqual(target_language(turns + [customer('Screen-symbol.jpeg', '2')]), 'ru')
        self.assertEqual(target_language(turns + [customer('OK','3','other@example.test')]), 'en')
        self.assertEqual(target_language([customer('Перезагружал устройство.')]), 'ru')
        self.assertEqual(target_language(turns, 'de'), 'de')
        for text in ('Ответьте на английском, пожалуйста.', 'Напишите мне по-английски.'):
            self.assertEqual(target_language([customer(MESSAGE + '\n' + text)]), 'en')
        self.assertEqual(target_language([customer(EN + ' Please reply in Russian.')]), 'ru')
        self.assertTrue(review_quality(dict(turns=turns,body=EN))['language_mismatch'])
        self.assertFalse(review_quality(dict(turns=turns,body=RU))['language_mismatch'])
        self.assertTrue(mismatched_generated_language(RU + ' Please send the file again.', 'ru'))
        self.assertEqual(first_reply({'turns':[customer('Спасибо!')]})['language'], 'ru')
        self.assertEqual(format_reply(generated_content('Здравствуйте! '+RU),{},'ru').count('Здравствуйте'),1)

    def test_promised_recording_and_positive_claims(self):
        for text in ('Завтра пришлю запись.', 'Завтра пришлю записи.'):
            with self.subTest(text=text):
                self.assertTrue(promised_video({}, customer(text), text))
        for reply in ('Мы уже просмотрели вашу запись.', 'Мы получили ваши записи.',
                      'Мы видели эту запись.', 'Спасибо за эти записи.', 'Благодарим за ваше видео.'):
            with self.subTest(reply=reply):
                self.assertTrue(claims_video_received(reply))

    def test_negated_and_future_recording_claims(self):
        for reply in ('Мы пока не получили вашу запись.', 'Когда мы получим вашу запись',
                      'Мы ещё не видели эти записи.', 'Мы не смогли посмотреть вашу запись.',
                      'Нам не удалось просмотреть ваше видео.', 'Вы не прислали нам запись.'):
            with self.subTest(reply=reply):
                self.assertFalse(claims_video_received(reply))

    def test_temporal_video_receipt_distinguishes_past_from_future(self):
        self.assertTrue(claims_video_received('Теперь, когда вы прислали видео, мы можем продолжить диагностику.'))
        self.assertFalse(claims_video_received('Когда мы получим вашу запись'))

    def test_negated_promise_and_request_for_recording(self):
        text = 'Я не пришлю вам записи.'
        self.assertFalse(promised_video({}, customer(text), text))
        self.assertFalse(claims_video_received('Мы хотели бы, чтобы вы прислали нам запись.'))
        self.assertFalse(claims_video_received('Мы хотели бы, чтобы вы повторно прислали нам запись.'))
        self.assertFalse(claims_video_received('Если вы отправили нам запись, сообщите дату.'))

    def test_gratitude_for_received_video_is_distinct_from_request(self):
        self.assertTrue(claims_video_received('Мы хотели бы поблагодарить вас за то, что вы прислали видео.'))
        self.assertFalse(claims_video_received('Мы хотели бы, чтобы вы прислали нам запись.'))

    def test_only_current_video_evidence_counts(self):
        turn = customer(MESSAGE)
        for iid, ext, pending in [('old','mp4',True),('test','png',True),('test','mov',False)]:
            item = {'filename':'clip.'+ext,'message_id':iid}
            self.assertEqual(promised_video({'attachments':[item]}, turn, MESSAGE), pending)

class RussianGeneration(unittest.TestCase):
    setUp = test_api.TestAPI.setUp
    tearDown = test_api.TestAPI.tearDown

    def test_first_draft_repairs_language_and_video_claims_before_return(self):
        for initial, repaired, expected in [(EN, RU, RU), ('Спасибо за присланное видео. Мы проверим ваше устройство.', RU, RU),
                                            (EN, 'Мы получили ваше видео. Спасибо за запись.', '')]:
            with self.subTest(initial=initial, repaired=repaired):
                async def generate(**kw):
                    return LLMGenerationResult(json.dumps(dict(draft_reply=initial if kw['tools'] else repaired,
                                                               status_label='AI-Draft-Ready')),'fake','fake',[],[])
                provider=SimpleNamespace(provider_name='fake',supports_images=False,generate_with_tools=AsyncMock(side_effect=generate))
                ctx=dict(thread_id='synthetic',turns=[customer(MESSAGE)],requested_language='auto',attachments=[])
                with patch('app.inquiry_resolution.resolve',AsyncMock(return_value={'models':[],'resolution_status':'resolved'})), patch('app.customer_erp.prepare',AsyncMock(return_value={'status':'not_needed','orders':[]})):
                    result=asyncio.run(AfterSalesAgentRunner(main.get_settings(),provider=provider).process_ticket(ctx))
                self.assertEqual(result['target_reply_language'], 'ru')
                self.assertEqual(result['draft_reply'], expected)
                self.assertIn('intends to send a recording later',provider.generate_with_tools.call_args_list[0].kwargs['user_prompt'])
                self.assertEqual(provider.generate_with_tools.await_count,2)
