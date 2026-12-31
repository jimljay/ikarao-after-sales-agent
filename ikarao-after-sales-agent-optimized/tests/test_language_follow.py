"""Offline-only language routing tests. No customer identifiers or live providers."""
import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
import test_api
from app import main
from app.agent_runner import AfterSalesAgentRunner, HOLDING_REPLIES, SAFETY_HOLDING_REPLIES
from app.attachment_reply import ACKNOWLEDGEMENTS
from app.email_parser import parse_website_form_submission
from app.llm_providers import LLMGenerationResult
from app.quick_reply import SERIAL_PHOTO_ACK, first_reply
from app.reply_language import customer_language, customer_reply_preference
from app.reply_quality import (THANKS_REPLIES, target_language, mismatched_generated_language,
                               review_quality, draft_readiness_error)
from app.review_archive import ReviewArchive

NL = 'Beste ik heb een nieuwe aansluiting en ik krijg geen muziek meer. Kunt u mij helpen?'
EN = 'Thank you for your message. Can you tell us which device you are using?'
REPLY = 'Bedankt voor uw bericht. Kunt u vertellen wat er op het scherm staat?'
FOOTER = '\n\nBest regards,\nIkarao Team'

def customer(body, sender='person@example.test'):
    return dict(id='m1', role='customer', sender=sender, body=body)

class Routing(unittest.TestCase):
    def test_quote_and_signature_are_not_the_request(self):
        for suffix in ['On Monday, Support wrote:', 'Op maandag schreef Support:',
                       'Van: Support\nVerzonden: maandag', '-----Original Message-----',
                       'Sent from my phone', 'Met vriendelijke groet,']:
            with self.subTest(suffix=suffix):
                turns=[customer(EN),customer(NL+'\n'+suffix+'\n'+EN*5)]
                self.assertEqual(target_language(turns),'nl')
                self.assertEqual(target_language(turns,'it'),'it')
                self.assertEqual(first_reply(dict(turns=turns))['language'],'nl')

    def test_short_audio_description_and_apple_mail_history(self):
        from app.reply_language import customer_samples
        text='Ik hoor niets.'
        turns=[customer(text+'\nOp dinsdag om 15:00 heeft Help <support@example.test> het volgende geschreven:\n'+EN)]
        self.assertEqual(next(customer_samples(turns)),text)
        self.assertEqual(target_language(turns),'nl')

    def test_date_and_attribution_required_for_cjk_history(self):
        from app.reply_language import customer_samples
        for marker in ('2025年3月2日，客服 写道：','2025年3月2日(日) 8:03 Sender <help@example.test>:',
                       '2025년 3월 2일 오전 8:03, Sender 님이 작성:'):
            self.assertEqual(target_language([customer('Geen geluid.\n'+marker+'\n'+EN)]),'nl')
            self.assertFalse(mismatched_generated_language(REPLY+'\n'+marker+'\n'+EN,'nl'))
        for line in ('2025年3月2日设备出现故障：','客服写道：','고객님이 작성:', '2025년 3월 2일 문제가 생겼습니다:'):
            self.assertEqual(next(customer_samples([customer(line+'\n'+NL)])),line+'\n'+NL)

    def test_short_update_never_uses_agent_or_different_buyer(self):
        turns=[customer(NL),dict(role='support', body=EN),customer('OK!')]
        self.assertEqual(target_language(turns),'nl')
        self.assertEqual(target_language([*turns[:-1], customer('No.')]),'nl')
        self.assertEqual(target_language(turns+[customer('OK','other@example.test')]),'en')
        self.assertEqual(target_language(turns+[customer('Merci beaucoup !')]),'fr')
        self.assertEqual(target_language(turns+[customer('我的设备无法启动。')]),'zh')

    def test_short_thanks_and_mixed_greetings(self):
        for language, text in [('zh','谢谢！'),('es','¡Gracias!'),('nl','Dank je wel!')]:
            self.assertEqual(first_reply({'turns':[customer(text)]})['body'],THANKS_REPLIES[language])
        self.assertEqual(target_language([customer('Hello, geen geluid.')]),'nl')
        self.assertEqual(target_language([customer('Hello, ich brauche Hilfe.')]),'de')
        self.assertTrue(mismatched_generated_language('Hello, '+REPLY,'nl'))

    def test_media_note_can_inherit_same_customer_without_dropping_a_new_request(self):
        latest = customer('Here is the screenshot.\nphoto.png\nOn Monday, Support wrote:\n'+EN)
        history = [customer(NL), dict(role='support', body=EN)]
        self.assertEqual(target_language([*history, latest]), 'nl')
        self.assertEqual(target_language([*history, {**latest, 'sender':'other@example.test'}]), 'en')
        latest['body'] = 'Here is the screenshot. Can you cancel my order and tell me which model to use?'
        self.assertEqual(target_language([*history, latest]), 'en')

    def test_localized_preferences_and_no_inheritance_from_quotes(self):
        for text, expected in [
            ('Le son se coupe. Pourriez-vous me répondre en anglais ?', 'en'),
            ('Mi dispositivo no funciona. ¿Podría responderme en francés?', 'fr'),
            ('Das Gerät funktioniert nicht. Antworten Sie bitte auf Französisch.', 'fr'),
            ('Караоке не работает, ответьте, пожалуйста, на английском.', 'en'),
            ('我的设备无法启动。请使用法语回复。', 'fr'),
        ]:
            with self.subTest(text=text):
                self.assertEqual(target_language([customer(text)]), expected)
                self.assertEqual(target_language([customer(text)], 'de'), 'de')
        for close in ('On Monday, Support wrote:', 'Begin forwarded message:'):
            self.assertEqual(target_language([customer(NL+'\n'+close+'\nPlease reply in German.')]), 'nl')
        self.assertEqual(target_language([customer('Bonjour. Je vais répondre en anglais si nécessaire. Merci !')]),'fr')

    def test_form_fields_and_quoted_errors(self):
        form=customer('Name: Test\nEmail: test@example.test\nDescription Of Problem: '+NL+
                      '\n- Proof of purchase: '+EN,'no-reply@powerfulform.com')
        self.assertEqual(target_language([form]),'nl')
        self.assertEqual(target_language([customer('Mi dispositivo muestra "Connection failed. Please try again". ¿Cómo puedo resolverlo?')]),'es')

    def test_spanish_powerfulform_excludes_upload_labels(self):
        description = ('Al iniciar la aplicación YouTube, se detiene intermitentemente el flujo de internet, '
                       'provocando cortes en la reproducción, ya hice pruebas y es esta situación')
        form = ('* Email: buyer@example.test\n* Description Of Problem: ' + description +
                '\n* Send a photo of your SN Number:\nphoto.jpg'
                '\n* After-sales problems(Upload your video...):\nvideo.mp4'
                '\nIf you have any questions, please contact us.')
        turn = customer(form, 'no-reply@powerfulform.com')
        turn['subject'] = 'Amazon Product Support Form'
        self.assertEqual(parse_website_form_submission(form)['problem_description'], description)
        self.assertEqual(customer_language([turn]), 'es')

    def test_upload_field_boundaries_preserve_customer_lines(self):
        description = 'Se detiene la reproducción.\n* Ya hice pruebas.'
        for bullet in '-*•':
            for label in ('Send a photo of your SN Number', 'After-sales problems(Upload your video...)',
                          'Proof of purchase'):
                with self.subTest(bullet=bullet, label=label):
                    body = f'Description Of Problem: {description}\n  {bullet} {label}: file.jpg'
                    self.assertEqual(parse_website_form_submission(body)['problem_description'], description)
        empty = 'Description Of Problem:\n* Send a photo of your SN Number:\nfile.jpg\nClick here'
        self.assertNotIn('problem_description', parse_website_form_submission(empty))

    def test_french_yahoo_forward_is_only_a_language_fallback(self):
        forward = ('Envoyé depuis Yahoo Mail pour iPhone\n\nDébut du message transféré :\n'
                   'De : Test <person@example.test>\nDate : 12 décembre\n\n'
                   'Le son se coupe. Please reply in German.')
        self.assertEqual(customer_language([customer(forward)]), 'fr')
        self.assertEqual(customer_reply_preference([customer(forward)]), '')
        self.assertEqual(customer_language([customer(NL), customer(forward)]), 'nl')
        self.assertEqual(customer_language([customer(EN + '\n' + forward)]), 'en')

    def test_troubleshooting_prose_without_greetings(self):
        for text, code in [('Se detiene la reproducción.', 'es'), ('Le son se coupe.', 'fr'),
                           ('Bildschirm bleibt schwarz.', 'de')]:
            with self.subTest(text=text):
                self.assertEqual(customer_language([customer(text)]), code)

    def test_english_complaint_ignores_foreign_surname(self):
        turn = customer("My speaker keeps cutting out and the screen is black.\nRegards,\nAna García",
                        'Ana García <buyer@example.test>')
        self.assertEqual(customer_language([turn]), 'en')

    def test_localized_templates_and_fixed_signature(self):
        for templates in (THANKS_REPLIES, SERIAL_PHOTO_ACK, HOLDING_REPLIES, SAFETY_HOLDING_REPLIES, ACKNOWLEDGEMENTS):
            from app.reply_quality import LANGUAGES
            self.assertEqual(set(templates), set(LANGUAGES) - {'auto'})
            for code,text in templates.items():
                with self.subTest(code=code,text=text):
                    self.assertFalse(mismatched_generated_language(text+FOOTER,code))
                    self.assertTrue(mismatched_generated_language(text+FOOTER,'en' if code!='en' else 'nl'))

    def test_mixed_unknown_and_old_wrong_language_are_not_accepted(self):
        for text in (REPLY+' Please send us a screenshot.', 'KaraFun Ikarao Break X1 Bluetooth',EN):
            self.assertTrue(mismatched_generated_language(text+FOOTER,'nl'))
            self.assertTrue(draft_readiness_error(text,'nl'))
        quality=review_quality(dict(turns=[customer(NL)],body=EN+FOOTER))
        self.assertEqual(quality['target_reply_language'],'nl')
        self.assertTrue(quality['language_mismatch'])
        self.assertFalse(mismatched_generated_language(REPLY+' Ikarao Break X1, KaraFun.'+FOOTER,'nl'))

class Generation(unittest.TestCase):
    setUp=test_api.TestAPI.setUp
    tearDown=test_api.TestAPI.tearDown

    def test_explicit_language_not_inherited_by_reused_draft(self):
        archive=ReviewArchive(self.tmp.name+'/language.db')
        archive.event('t','d','generated',dict(parent_message_id='m1',requested_language='fr',target_reply_language='fr'))
        for identifier,stale,expected in [('m1',False,'fr'),('m2',False,None),('m1',True,None)]:
            evidence=archive.draft_evidence('d',dict(thread_id='t',latest_message_id=identifier,stale=stale))
            self.assertEqual(evidence.get('requested_language'),expected)

    def test_one_tool_free_repair_then_stop(self):
        for repaired in [REPLY, EN, 'KaraFun X1',REPLY+' Please send a photo.']:
            with self.subTest(repaired=repaired):
                async def generate(**kw):
                    return LLMGenerationResult(json.dumps(dict(draft_reply=EN if kw['tools'] else repaired,
                        status_label='AI-Draft-Ready')),'fake','fake',[],[])
                provider=SimpleNamespace(provider_name='fake',supports_images=False,generate_with_tools=AsyncMock(side_effect=generate))
                ctx=dict(thread_id='t',turns=[customer(NL+'\nOn Monday, Support wrote:\n'+EN)])
                with patch('app.inquiry_resolution.resolve',AsyncMock(return_value={'models':[],'resolution_status':'resolved'})),patch('app.customer_erp.prepare',AsyncMock(return_value={'status':'not_needed','orders':[]})):
                    result=asyncio.run(AfterSalesAgentRunner(main.get_settings(),provider=provider).process_ticket(ctx))
                calls=provider.generate_with_tools.call_args_list
                self.assertEqual(len(calls),2)
                self.assertIn('荷兰语 (nl)',calls[0].kwargs['user_prompt'])
                self.assertFalse(calls[-1].kwargs['tools'])
                self.assertEqual(result['draft_reply'],REPLY if repaired==REPLY else '')
                self.assertEqual(result['processing_error'],repaired!=REPLY)

    def test_batch_auto_and_explicit_english(self):
        for tid,choice,text,code in [('t1','auto',REPLY,'nl'),('t2','en',EN,'en')]:
            self.gmail.contexts[tid]={**test_api.context(tid),'turns':[customer(NL)],'latest_received_ms':20}
            self.runner.process_ticket.return_value={**test_api.good_result(),'draft_reply':text}
            with patch('app.main.automatic_scan_active',return_value=True):
                response=asyncio.run(main.handle_thread(tid,auto_payload=dict(
                    received_after_ms=1,reply_language=choice,reply_language_explicit=True)))
            self.assertEqual(response['action'],'draft_created')
            self.assertEqual(self.runner.process_ticket.call_args.args[0]['reply_language'],code)

    def test_failed_repair_is_terminal_for_prepare_worker(self):
        self.gmail.contexts['t1']={**test_api.context('t1'),'turns':[customer(NL)]}
        self.runner.process_ticket.return_value=dict(processing_error=True,draft_reply='',language_repair='fallback')
        self.assertEqual(asyncio.run(main.handle_thread('t1'))['action'],'needs_manual')
        self.assertFalse(self.gmail.created)
