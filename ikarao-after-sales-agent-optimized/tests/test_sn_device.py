"""Synthetic SN evidence through the actual profile, inquiry and drafting paths."""
import asyncio
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import test_api
import test_workbench
from test_backend_profiles_knowledge import workbook
from app import customer_inquiry, customer_profiles, main, sn_device
from app.agent_runner import AfterSalesAgentRunner
from app.inquiry_resolution import resolve
from app.llm_providers import LLMGenerationResult
from app.product_knowledge import KnowledgeStore
from app.workbench_features import FeatureStore, extract_candidates

EMAIL='sample@example.test'


def view(body, **extra):
    return {'thread_id':'t1','turns':[{'id':'m1','role':'customer','sender':EMAIL,'body':body}],**extra}


def serials(body):
    return [c['value'] for c in extract_candidates(view(body)) if c['field']=='serial_number']


class SerialClues(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store=FeatureStore(Path(tmp.name)/'data.db','support@example.test')
        self.settings=SimpleNamespace(llm_api_key='',llm_model='mock',llm_provider='mock')

    def resolve(self,record,provider=None):
        return asyncio.run(resolve(self.store,record,EMAIL,self.settings,provider))

    def summary(self,record,value):
        return customer_inquiry.product_summary(record,EMAIL,value,self.store.customer(EMAIL),self.store.mailbox)[0]

    def test_five_families_three_color_codes_and_zero_padding(self):
        for family,nums in [('X','12'),('S','123')]:
            for n in nums:
                for prefix,color in [('bk','黑色'),('Gd','金色'),('SL','')]:
                    for pad in ('0',''):
                        serial=prefix+family.lower()+pad+n+'-DEMO123'
                        record=view('SN: '+serial)
                        value=self.resolve(record)
                        self.assertEqual(value['models'],[('Break X' if family=='X' else 'Shell S')+n])
                        self.assertEqual(value['sn_color'],color)
                        self.assertFalse(value['sn_conflict'])
                        self.assertEqual(self.summary(record,value)['serial_number'],serial)

    def test_model_aliases_and_explicit_conflict_win_over_a_semantic_prefix_guess(self):
        self.assertEqual(customer_inquiry.models_in('X01 or S02?'),['Break X1','Shell S2'])
        provider=SimpleNamespace(generate_with_tools=AsyncMock(return_value=SimpleNamespace(raw_text=json.dumps(
            dict(models=[dict(name='Break X1',message_id='m1')],fact_ids=[],issue='help',reason='serial')))))
        result=self.resolve(view('My Shell S2. SN: BKX01-DEMO123'),provider)
        self.assertEqual(result['models'],['Shell S2'])
        self.assertEqual(result['sn_color'],'')
        self.assertTrue(result['sn_conflict'])

    def test_model_name_has_no_finish_and_complete_serial_stays_editable(self):
        for name in ('Ikarao Break X1 (Black)','Black Break X1','Break X1 黑色'):
            record=view('My Break X1, S/N: BKX012608010345',thread_id=name)
            provider=SimpleNamespace(generate_with_tools=AsyncMock(return_value=SimpleNamespace(raw_text=json.dumps(
                dict(models=[dict(name=name,message_id='m1')],fact_ids=[],issue='help',reason='label')))))
            result=self.resolve(record,provider)
            self.assertEqual(result['models'],['Break X1'])
            self.assertEqual(self.summary(record,result),{'product':'Break X1','serial_number':'BKX012608010345'})

    def test_prefix_not_full_sn_unknown_and_non_device_tokens(self):
        for token in ('BKX1','bkX01','SLX1','GDS02'):
            record=view('SN: '+token)
            result=self.resolve(record)
            self.assertTrue(result['models'])
            self.assertNotIn('serial_number',self.summary(record,result))
            self.assertEqual(serials(record['turns'][0]['body']),[])
        for text in ('Order number: BKX01234567','订单号：BKX1123456','SKU: BKX1-TEST123',
                     'https://test.invalid/path/BKX01234567','example.test/a/GDS02345678',
                     'BKX01234567@example.test','a+gds2-abc123@example.test','info@BKX01234567.test',
                     'Tracking No. BKX01234567','aBKX01234567','BKX91234567','SLX003123456'):
            self.assertFalse(sn_device.hints(text,'m1','body'),text)
            self.assertFalse(serials(text),text)
        text='SN: BKX01234567\nOrder number: GDS02345678'
        self.assertEqual(serials(text),['BKX01234567'])
        self.assertEqual(self.resolve(view(text))['models'],['Break X1'])
        self.assertEqual(self.resolve(view('SN: ZZX01234567'))['models'],[])

    def test_same_message_trusted_attachment_only_and_conflict(self):
        row=dict(status='read',message_id='m1',filename='label.png',engine='ocr',confidence=.97,text='gds2a00000000123')
        for change in ({'status':'failed'},{'confidence':.4},{'message_id':'wrong'},{'thread_id':'wrong'}):
            self.assertEqual(self.resolve(view('Photo',attachment_readings=[{**row,**change}]))['models'],[])
        record=view('Photo',attachment_readings=[row])
        value=self.resolve(record)
        self.assertEqual((value['models'],value['sn_color']),(['Shell S2'],'金色'))
        self.assertEqual(self.summary(record,value)['serial_number'],row['text'])
        conflict=self.resolve(view('SN: BKX01234567',attachment_readings=[row]))
        self.assertTrue(conflict['sn_conflict'])
        self.assertEqual((conflict['models'],conflict['sn_color']),([],''))
        self.assertTrue(self.resolve(view('My Shell S1, SN: BKX01234567'))['sn_conflict'])

    def test_resolved_empty_cache_invalidated_and_reused(self):
        record=view('Please help. SN: BKX01234567')
        value=customer_inquiry.ensure(self.store,record,EMAIL)
        with self.store.db() as db:
            db.execute("UPDATE customer_inquiries SET value=json_set(value,'$.models',json('[]'),'$.fingerprint','old','$.resolution_key','old','$.resolution_status','resolved')")
        provider=SimpleNamespace(generate_with_tools=AsyncMock(return_value=SimpleNamespace(raw_text=json.dumps(
            dict(models=[],fact_ids=[],issue='help',reason='no literal model name')))))
        result=self.resolve(record,provider)
        self.assertEqual(result['models'],['Break X1'])
        self.assertGreater(result['revision'],value['revision'])
        self.assertEqual(result,self.resolve(record,provider))
        provider.generate_with_tools.assert_awaited_once()

    def test_clear_sn_stays_clear_after_reread_ingestion_and_semantic_selection(self):
        record=view('My Break X1, SN: BKX01-DEMO123')
        original=self.resolve(record)
        self.assertEqual(original['sn_color'],'黑色')
        saved=customer_profiles.manual_save(self.store,EMAIL,{'serial_number':''},[],0,'staff','t1',
                                            inquiry_revision=original['revision'])
        self.assertEqual(saved['inquiry']['sn_color'],'')
        customer_profiles.ingest(record,s=self.store)
        async def select(**kw):
            facts=json.loads(kw['user_prompt'])['facts']
            return SimpleNamespace(raw_text=json.dumps(dict(models=[dict(name='Break X1',message_id='m1')],
                fact_ids=list(facts),issue='help',reason='model explicit')))
        provider=SimpleNamespace(generate_with_tools=AsyncMock(side_effect=select))
        for _ in range(2):
            current=self.resolve(record,provider)
            self.assertEqual(current['sn_color'],'')
            self.assertNotIn('serial_number',self.summary(record,current))

    def test_foreign_attachments_and_embedded_unreliable_ocr_cannot_reenter_via_profile(self):
        for i,extra in enumerate(({'thread_id':'other'}, {'engine':'docx-text','embedded_images_read':1,'confidence':.2},
                                  {'engine':'xlsx-text','embedded_images_read':1,'confidence':None})):
            row=dict(status='read',message_id='m1',filename='label.docx',engine='text',text='SN: BKX01-DEMO123')
            record=view('Photo',attachment_readings=[{**row,**extra}],thread_id='case'+str(i))
            customer_profiles.ingest_enriched(record,self.store)
            result=self.resolve(record)
            self.assertEqual((result['models'],result['sn_color']),([],''))
            self.assertNotIn('serial_number',self.summary(record,result))

    def test_staff_correction_kept_when_serial_contradicts_it(self):
        record=view('SN: BKX01234567')
        initial=self.resolve(record)
        customer_profiles.manual_save(self.store,EMAIL,{},[],0,'staff','t1',dict(models=['Shell S2'],revision=initial['revision']))
        result=self.resolve(record)
        self.assertTrue(result['manual'])
        self.assertTrue(result['sn_conflict'])
        self.assertEqual(result['models'],['Shell S2'])
        customer_profiles.manual_save(self.store,EMAIL,{'serial_number':'GDS02-TEST123'},[],1,'staff','t1',
                                      inquiry_revision=result['revision'])
        result=self.resolve(record)
        self.assertEqual(result['models'],['Shell S2'])
        self.assertFalse(result['sn_conflict'])
        self.assertEqual(result['sn_color'],'金色')
        self.assertEqual(self.summary(record,result)['serial_number'],'GDS02-TEST123')


class SerialEntryPoints(unittest.TestCase):
    setUp=test_workbench.TestWorkbench.setUp
    tearDown=test_workbench.TestWorkbench.tearDown
    ready=test_api.TestAPI.ready

    def test_existing_local_reading_without_redownload(self):
        from app.document_reading import ENGINE
        from app.mail_sync import store
        self.data['turns'][0].update(id='m1',body='Here is the label.')
        store().save_message_reading('t1',ENGINE,dict(message_id='m1',index=0,filename='label.png',
             status='read',engine='ocr',confidence=.99,text='SN: SLX1-DEMO123'))
        response=self.client.get('/review/threads/t1/customer-profile',headers=test_api.HEADERS)
        self.assertEqual(response.status_code,200,response.text)
        value=response.json()
        self.assertEqual(value['inquiry']['models'],['Break X1'])
        self.assertEqual(value['inquiry']['sn_color'],'')
        self.assertEqual(value['profile']['product_summary']['serial_number'],'SLX1-DEMO123')
        self.assertEqual(value['profile']['product_summary_sources']['serial_number']['method'],'attachment_ocr')

    def test_final_prose_cannot_guess_color_generation_date_or_conflicting_voltage(self):
        settings=replace(main.get_settings(),llm_api_key='')
        provider=SimpleNamespace(provider_name='offline',supports_images=False,generate_with_tools=AsyncMock())
        runner=AfterSalesAgentRunner(settings,provider=provider)
        for i,(text,reply) in enumerate([
            ('SN: SLX1-DEMO123','Your speaker is a silver Break X1.'),
            ('SN: GDS02-DEMO123','Your unit was manufactured in August 2024.'),
            ('SN: BKX01-DEMO123','Your speaker is a second-generation model.'),
            ('SN: BKX01-DEMO123','You have the WBT1032B hardware revision.'),
            ('Shell S2 SN: BKX01-DEMO123','Please use a 12 V charger with this speaker.'),
            ('SN: BKX01-DEMO123','What is your speaker model?')]):
            with self.subTest(reply=reply):
                provider.generate_with_tools.return_value=LLMGenerationResult(json.dumps(dict(
                    status_label='AI-Draft-Ready',draft_reply=reply)),'offline','mock',[],[])
                result=asyncio.run(runner.process_ticket(view(text,thread_id='test'+str(i),reply_language='en')))
                self.assertTrue(result['processing_error'])
                self.assertEqual(result['draft_reply'],'')
                self.assertEqual(result['reply_focus_review']['status'],'blocked')
                self.assertEqual(result['status_label'],'AI-Escalation')

    def test_contextual_batch_revision_and_silver_uncertainty(self):
        inquiry={'models':['Break X1'],'sn_hints':sn_device.hints('SLX1','m1','customer_mail')}
        for text in ('Your serial number indicates an August 2026 production run.',
                     'The serial number indicates a newer hardware revision.',
                     '根据 SN 推断，这是 2026 年 8 月的生产批次。',
                     '从SN可以判断属于较新的硬件版本。',
                     '仅凭 SN 无法确认是否为银色，但您的设备确实是银色。',
                     'I can’t confirm whether the speaker is silver, but your unit is silver.'):
            self.assertTrue(sn_device.reply_problem(text,inquiry,{}),text)
        for text in ('I can’t confirm whether the speaker is silver from its serial number alone.',
                     'We cannot determine if it is silver from the SN alone.',
                     '仅凭 SN 无法确认是否为银色。','仅凭序列号无法判断这台设备是否为银色。',
                     '您的来信提到 2026 年 8 月的活动。','请核对包装上的生产批次。',
                     'The update is available for newer hardware.',
                     'The SN alone cannot show whether this is a newer hardware revision.',
                     '无法根据SN确认是否属于较新的硬件版本。'):
            self.assertFalse(sn_device.reply_problem(text,inquiry,{}),text)

    def test_color_only_enters_drafting_for_a_relevant_request(self):
        settings=replace(main.get_settings(),llm_api_key='')
        provider=SimpleNamespace(provider_name='offline',supports_images=False,generate_with_tools=AsyncMock())
        runner=AfterSalesAgentRunner(settings,provider=provider)
        for idx,(question,reply,relevant,blocked) in enumerate([
            ('The screen is black.', 'I understand the screen stays black when you power it on.',False,False),
            ('My screen is blank.', 'Your black Break X1 needs a closer look.',False,True),
            ('What color is this device?', 'The serial prefix indicates a black Break X1.',True,False)]):
            with self.subTest(question=question):
                provider.generate_with_tools.reset_mock()
                provider.generate_with_tools.return_value=LLMGenerationResult(json.dumps(dict(
                    status_label='AI-Draft-Ready',draft_reply=reply)),'offline','mock',[],[])
                result=asyncio.run(runner.process_ticket(view(question+' SN: BKX012608010345',
                    thread_id='finish'+str(idx),reply_language='en')))
                prompt=provider.generate_with_tools.call_args_list[0].kwargs['user_prompt']
                self.assertEqual('黑色' in prompt,relevant)
                self.assertNotIn('sn_hints',prompt)
                self.assertEqual(result['inquiry_devices'],['Break X1'])
                self.assertEqual(result['processing_error'],blocked)
                self.assertEqual(bool(result['draft_reply']),not blocked)

    def test_actual_agent_gets_common_facts_no_revision_guess_or_conflicting_voltage(self):
        settings=replace(main.get_settings(),llm_api_key='')
        kb=KnowledgeStore(Path(self.tmp.name)/'kb.db',settings.support_email)
        src=kb.import_source(workbook(),'fixture.xlsx','staff')
        kb.activate(src['id'],src['revision'],True,'staff')
        provider=SimpleNamespace(provider_name='offline',supports_images=False,generate_with_tools=AsyncMock(
            return_value=LLMGenerationResult(json.dumps(dict(status_label='AI-Draft-Ready',
                draft_reply='Please check the hardware label before selecting a charger.')),'offline','mock',[],[])))
        runner=AfterSalesAgentRunner(settings,provider=provider)
        with patch('app.product_knowledge.store',return_value=kb):
            result=asyncio.run(runner.process_ticket(view('BKX01: What charging voltage and Android version?')))
            prompt=provider.generate_with_tools.call_args_list[0].kwargs
            self.assertEqual(result['inquiry_devices'],['Break X1'])
            self.assertTrue(result['knowledge_requires_version'])
            self.assertIn('Android 12',prompt['user_prompt'])
            self.assertNotIn('12 V',prompt['user_prompt'])
            self.assertIn('Do not ask for an already identified model',prompt['system_instruction'])
            conflict=asyncio.run(runner.process_ticket(view('My Shell S2, SN: BKX01-DEMO123. Charging voltage?')))
            self.assertEqual(conflict['knowledge_status'],'serial_conflict')
            self.assertEqual(conflict['knowledge_references'],[])

    def test_repeat_request_respects_actual_object_and_negation(self):
        for phrase in ('Please send us a photo of the serial label.',
                       'We still need your serial number to check.',
                       'Please provide these details:\n1. Software version\n2. Device S/N',
                       'Please share:\r\n- A photo of the serial label',
                       'Please share a picture of the S/N sticker.',
                       '请再发一下机器序列号照片。'):
            self.assertTrue(sn_device.asks_for_serial(phrase),phrase)
        for phrase in ('Could you please share your current software version, not your serial number?',
                       'There is no need to resend your serial number.',
                       'We can confirm your serial number is on file.',
                       'No need to send these again:\n1. Serial number\n2. Order number',
                       'Please share the serial number for the other unit.',
                       'We received your serial number. Please send the firmware version.',
                       '请提供第二台设备的序列号。','无需再发送序列号，请告知软件版本。'):
            self.assertFalse(sn_device.asks_for_serial(phrase),phrase)

    def test_about_serial_reaches_agent_and_prevents_repeated_request(self):
        settings=replace(main.get_settings(),llm_api_key='')
        provider=SimpleNamespace(provider_name='offline',supports_images=False,generate_with_tools=AsyncMock())
        runner=AfterSalesAgentRunner(settings,provider=provider)
        sn='BKX1e78901230008'
        row=dict(message_id='m1',index=0,status='read',mime_type='image/jpeg',filename='about.jpeg',
                 engine='tesseract',text='Serial Number\n'+sn+'\nApp Version V2.5.1',
                 confidence=.08,sn_scores={'1':.91})
        for status,reply,blocked in [
            ('read','Thanks for the screenshot. We need to check whether a rollback is available for this unit.',False),
            ('read','Could you please share your device Serial Number to check if a rollback is possible?',True),
            ('pending','Please provide your serial number so we can check which firmware applies.',True)]:
            with self.subTest(reply=reply):
                provider.generate_with_tools.reset_mock()
                provider.generate_with_tools.return_value=LLMGenerationResult(json.dumps(dict(
                    status_label='AI-Draft-Ready',draft_reply=reply)),'offline','mock',[],[])
                ctx=view('Can I roll back the update on my Break X1?',thread_id='about-'+status,
                         reply_language='en',attachment_readings=[row if status=='read' else
                         dict(message_id='m1',status='pending',filename='about.jpeg',mime_type='image/jpeg')])
                # Even a reviewer accepting a redundant request must not let it through.
                with patch('app.attachment_reply.check',new=AsyncMock(return_value=(reply,'accepted'))):
                    result=asyncio.run(runner.process_ticket(ctx))
                prompt=provider.generate_with_tools.call_args_list[0].kwargs
                if status=='read':
                    self.assertIn(sn,prompt['user_prompt'])
                    self.assertIn('"serial_received": true',prompt['user_prompt'])
                    self.assertIn('Do not request it',prompt['system_instruction'])
                else:
                    self.assertNotIn(sn,prompt['user_prompt'])
                self.assertEqual(bool(result['draft_reply']),not blocked)
