import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock,patch

import test_api
from app import main
from app.agent_runner import AfterSalesAgentRunner
from app.customer_inquiry import clean
from app.email_parser import customer_evidence_body
from app.llm_providers import LLMGenerationResult
from app.mail_display import split_quoted_content
from app.quick_reply import first_reply,pending_serial_photo
from app.workbench_features import extract_candidates

LATEST="I have attached a picture with the serial number."
GLUED="\xa0Sent from my Galaxy\n-------- Original message --------From: Support Date: Tuesday Subject: Re: Echo Tab 于十二月写道：此前内容"
PHOTO={'message_id':'three','index':0,'filename':'label.jpg','mime_type':'image/jpeg'}

def example(body):
    return {'thread_id':'example','subject':'Re: Echo Tab','turns':[
        {'role':'customer','id':'one','sender':'buyer@example.test','body':'My Break X1 has no Echo option in Mic mode.'},
        {'role':'support','id':'two','sender':'support@example.test','body':'Please send a photo of the serial number label.'},
        {'role':'customer','id':'three','sender':'buyer@example.test','body':body,'attachments':[PHOTO]}],
        'attachment_readings':[{**PHOTO,'status':'retryable_error'}]}

class SerialPhotos(unittest.TestCase):
    def test_mobile_html_flattened_quote_and_signature(self):
        raw=LATEST+GLUED
        prefix,quote=split_quoted_content(raw)
        self.assertEqual(prefix+quote,raw)
        self.assertTrue(quote.lstrip().startswith('-------- Original'))
        self.assertEqual(clean(raw),LATEST)
        self.assertNotIn('写道',customer_evidence_body(raw))
        view=example(raw)
        self.assertEqual(first_reply(view)['language'],'en')
        self.assertIn('serial-number photo',first_reply(view)['body'])
        self.assertIn('序列号照片',first_reply(view,'zh')['body'])

    def test_short_submission_is_not_a_serial_value_and_other_files_stay_separate(self):
        view=example('Photos of the S/N attached.')
        self.assertIn('serial-number photo',first_reply(view)['body'])
        self.assertFalse([c for c in extract_candidates(view) if c['field']=='serial_number'])
        view['turns'][-1]['attachments']=[]
        view['attachment_readings'][0]['message_id']='another'
        self.assertFalse(pending_serial_photo(view,view['turns'][-1]))

    def test_legacy_spurious_serial_is_suppressed_but_manual_and_real_values_survive(self):
        from app.profile_records import normalize
        def record(serial,method):
            return {'serial_number':serial,'sources':{'serial_number':{'method':method}}}
        rows=[record('attached','customer_mail'),record('below','manual'),record('A1B2C3','customer_mail')]
        clean_profile=normalize({'purchases':rows})
        self.assertEqual([r['serial_number'] for r in clean_profile['purchases']],['below','A1B2C3'])
        self.assertFalse(any(r.get('serial_number') for r in clean_profile['product_clues']))
        view=example('S/N: attached. S/N: photo. S/N: below. S/N: REALCODE.')
        facts=[c['value'] for c in extract_candidates(view) if c['field']=='serial_number']
        self.assertEqual(facts,['REALCODE'])

    def test_new_questions_and_read_results_are_not_swallowed(self):
        view=example(LATEST+' Can I also connect a TV?')
        self.assertFalse(pending_serial_photo(view,view['turns'][-1]))
        view=example(LATEST)
        view['attachment_readings'][0]['status']='read'
        self.assertTrue(pending_serial_photo(view,view['turns'][-1]))
        view['attachment_readings'][0].update(text='S/N: UNIT012345',confidence=.96)
        self.assertFalse(pending_serial_photo(view,view['turns'][-1]))

class SerialPhotoDraft(unittest.TestCase):
    setUp=test_api.TestAPI.setUp
    tearDown=test_api.TestAPI.tearDown
    def test_failed_or_fabricated_reading_cannot_appear_in_reply(self):
        result=LLMGenerationResult(json.dumps({'draft_reply':'I verified the SN is MADEUP123. Please send it again.',
                                   'accepted':True,'status_label':'AI-Draft-Ready'}),'mock','mock',[],[])
        for failure in [None,TimeoutError()]:
            view=example(LATEST+GLUED)
            provider=SimpleNamespace(provider_name='mock',supports_images=False,
                                     generate_with_tools=AsyncMock(return_value=result,side_effect=failure))
            with patch('app.inquiry_resolution.resolve',AsyncMock(return_value={'models':['Break X1'],'status':'identified'})),patch('app.customer_erp.prepare',AsyncMock(return_value={'status':'not_needed','orders':[]})):
                out=asyncio.run(AfterSalesAgentRunner(main.get_settings(),provider=provider).process_ticket(view))
            self.assertEqual(out['attachment_review'],'serial_photo_received')
            self.assertFalse(out['processing_error'])
            self.assertIn('Break X1',out['draft_reply'])
            self.assertIn('serial-number photo',out['draft_reply'])
            self.assertNotRegex(out['draft_reply'],r'MADEUP|send it again|verified|[一-鿿]')

class SerialPhotoOpening(unittest.TestCase):
    import test_workbench as workbench
    setUp=workbench.TestWorkbench.setUp
    tearDown=workbench.TestWorkbench.tearDown
    ready=test_api.TestAPI.ready

    def test_prepare_reply_returns_editable_customer_language_before_ocr(self):
        from app import review_routes
        from unittest.mock import Mock
        view=example(LATEST+GLUED)
        view.update(latest_rfc_id='<test@example.test>',thread_revision='rev')
        view['attachment_readings']=[]
        self.gmail.find_workbench_draft=Mock(return_value=None)
        with patch('app.mail_sync.store',return_value=SimpleNamespace(get=lambda _:view)),patch.object(review_routes,'start_selected_job'):
            r=self.client.post('/review/threads/example/prepare-reply',headers=test_api.HEADERS,json={'confirmed':True})
        self.assertEqual(r.status_code,200,r.text)
        provisional=r.json()['provisional']
        self.assertEqual(provisional['language'],'en')
        self.assertIn('serial-number photo',provisional['body'])
        self.assertEqual(provisional['message_id'],'three')
        self.gmail.update_review_draft.assert_not_called()
        self.gmail.send_review_draft.assert_not_called()
